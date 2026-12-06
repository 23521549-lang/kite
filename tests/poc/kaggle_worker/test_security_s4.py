"""Security S4 (Pha 4, vong 3): gateway + worker token + spend caps, attacked by test.

Scope: worker Bearer auth (digest-only storage, >=24 chars, per-worker tokens),
claim_session refusal of a second session, 90 s heartbeat liveness, /status
secret scan, relay reserve/settle (hold before the upstream call, settle at the
real usage or at the full estimate, never zero/negative), UTC day/month caps,
stop_requested stickiness, per-launch token expiry (max_hours + 30 min),
MAX_FAILURES=2 autostart stop. Thresholds: pha4/nguong-dang-ky.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
from datetime import datetime, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

from poc.kaggle_worker import relay as relay_module
from poc.kaggle_worker.config import ConfigError, gateway_workers, validate_config
from poc.kaggle_worker.gateway import GatewayError, ModelGateway, WorkerAuth, create_app
from poc.kaggle_worker.launcher import KaggleLauncher
from poc.kaggle_worker.relay import RelayCancelled, RelayError, RelayWorker, SpendLedger

from tests.poc.kaggle_worker.test_launcher import make, raw_config
from tests.poc.kaggle_worker.test_relay import DAY, openai_answer, spec

TOKEN_A = "a" * 32
TOKEN_B = "b" * 32
COMPLETION = {
    "id": "chatcmpl-s4", "object": "chat.completion", "created": 1, "model": "qwen3.6",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
}


def make_gateway(**kwargs) -> ModelGateway:
    return ModelGateway(
        [WorkerAuth("w1", TOKEN_A, ("qwen3.6", "devstral")), WorkerAuth("w2", TOKEN_B, ("qwen3.6",))],
        **kwargs,
    )


def auth(token: str, session: str | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    if session is not None:
        headers["X-Kite-Session"] = session
    return headers


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ worker auth
def test_s4_short_duplicate_and_reused_worker_tokens_are_refused(tmp_path):
    with pytest.raises(ValueError):
        ModelGateway([WorkerAuth("w1", "x" * 23, ("m",))])          # under 24 characters
    ModelGateway([WorkerAuth("w1", "x" * 24, ("m",))])              # exactly 24: allowed
    with pytest.raises(ValueError):
        ModelGateway([WorkerAuth("w1", TOKEN_A, ("m",)), WorkerAuth("w2", TOKEN_A, ("m",))])
    with pytest.raises(ValueError):
        ModelGateway([WorkerAuth("w1", TOKEN_A, ("m",)), WorkerAuth("w1", TOKEN_B, ("m",))])
    # The config layer refuses the same shapes with a clean ConfigError, not a crash later.
    raw = raw_config(tmp_path)
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("short\n")
    with pytest.raises(ConfigError):
        gateway_workers(validate_config(raw))
    raw = raw_config(tmp_path, second=True)
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("t" * 40 + "\n")
    (tmp_path / "secrets" / "worker_token_kaggle-an").write_text("t" * 40 + "\n")
    with pytest.raises(ConfigError):
        gateway_workers(validate_config(raw))
    (tmp_path / "secrets" / "worker_token_kaggle-an").write_text("u" * 40 + "\n")
    assert len(gateway_workers(validate_config(raw))) == 2


def test_s4_gateway_keeps_only_digests_and_a_digest_is_not_a_token():
    gateway = make_gateway()
    blob = repr(vars(gateway)) + "".join(repr(vars(w)) for w in gateway.workers.values())
    assert TOKEN_A not in blob and TOKEN_B not in blob             # plaintext nowhere in the gateway
    assert digest(TOKEN_A) in blob and digest(TOKEN_B) in blob     # only SHA-256 digests are kept
    assert gateway.authenticate(f"Bearer {TOKEN_A}") == "w1"
    assert gateway.authenticate(f"Bearer {TOKEN_B}") == "w2"
    assert gateway.authenticate(f"Bearer {digest(TOKEN_A)}") is None   # a leaked digest does not authenticate
    assert gateway.authenticate(f"Bearer {TOKEN_A[:-1]}z") is None     # one character off
    assert gateway.authenticate(f"Bearer {TOKEN_A} ") == "w1"          # surrounding space is trimmed
    assert gateway.authenticate("Bearer ") is None
    assert gateway.authenticate(TOKEN_A) is None
    assert gateway.authenticate(None) is None


def test_s4_wrong_short_lowercase_and_missing_tokens_get_401_on_every_worker_route():
    async def scenario():
        async with TestClient(TestServer(create_app(make_gateway()))) as client:
            routes = [("POST", "/worker/heartbeat", {"json": {"ready": True}}),
                      ("GET", "/worker/jobs?wait=0", {}),
                      ("POST", "/worker/jobs/nope/result", {"json": {"status": "ok", "response": COMPLETION}}),
                      ("POST", "/worker/jobs/nope/chunks", {"json": {"start": 0, "chunks": []}}),
                      ("GET", "/worker/code", {})]
            bad_headers = [{}, {"Authorization": "Bearer short"}, {"Authorization": "Bearer " + "x" * 32},
                           {"Authorization": f"bearer {TOKEN_A}"}, {"Authorization": f"Token {TOKEN_A}"},
                           {"Authorization": TOKEN_A}]
            for method, path, kwargs in routes:
                for headers in bad_headers:
                    response = await client.request(method, path, headers=headers, **kwargs)
                    assert response.status == 401, (method, path, headers)
            good = auth(TOKEN_A)
            assert (await client.post("/worker/heartbeat", json={"ready": True}, headers=good)).status == 200
            assert (await client.get("/worker/jobs?wait=0", headers=good)).status == 204
            assert (await client.post("/worker/jobs/nope/result", json={"status": "ok"}, headers=good)).status == 409
            assert (await client.get("/worker/code", headers=good)).status == 404   # authenticated, just not served
    asyncio.run(scenario())


def test_s4_cross_worker_token_cannot_complete_stream_or_heartbeat_for_another():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                              headers=auth(TOKEN_A, "one"))
            chat = asyncio.create_task(client.post("/v1/chat/completions", json={
                "model": "qwen3.6", "stream": True, "messages": [{"role": "user", "content": "hi"}]}))
            job = await (await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "one"))).json()
            chunk = {"id": "c", "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}]}
            stolen_chunks = await client.post(f"/worker/jobs/{job['job_id']}/chunks",
                                              json={"start": 0, "chunks": [chunk]}, headers=auth(TOKEN_B, "two"))
            stolen_result = await client.post(f"/worker/jobs/{job['job_id']}/result",
                                              json={"status": "ok", "response": COMPLETION},
                                              headers=auth(TOKEN_B, "two"))
            assert stolen_chunks.status == 409 and stolen_result.status == 409
            await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "devstral"},
                              headers=auth(TOKEN_B, "two"))
            assert gateway.workers["w1"].loaded_model == "qwen3.6"   # w2's beat touched only w2
            done = await client.post(f"/worker/jobs/{job['job_id']}/result",
                                     json={"status": "ok", "response": COMPLETION}, headers=auth(TOKEN_A, "one"))
            assert done.status == 200
            answer = await chat
            assert answer.status == 200 and "ok" in await answer.text()
    asyncio.run(scenario())


# ------------------------------------------------------------------ claim_session
def test_s4_second_session_is_refused_everywhere_but_the_holder_keeps_working():
    async def scenario():
        now = [1000.0]
        gateway = make_gateway(clock=lambda: now[0])
        async with TestClient(TestServer(create_app(gateway))) as client:
            first = await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                                      headers=auth(TOKEN_A, "one"))
            assert (await first.json())["stop"] is False
            job = await gateway.submit({"model": "qwen3.6", "messages": []}, stream=True)
            got = await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "one"))
            assert (await got.json())["job_id"] == job.job_id
            second = await client.post("/worker/heartbeat", json={"ready": True, "draining": True},
                                       headers=auth(TOKEN_A, "two"))
            body = await second.json()
            assert body["stop"] is True and body["duplicate"] is True
            assert (await client.get("/worker/jobs?wait=0", headers=auth(TOKEN_A, "two"))).status == 409
            chunk = {"id": "c", "choices": [{"index": 0, "delta": {"content": "gia"}, "finish_reason": None}]}
            forged_chunks = await client.post(f"/worker/jobs/{job.job_id}/chunks",
                                              json={"start": 0, "chunks": [chunk]}, headers=auth(TOKEN_A, "two"))
            forged_result = await client.post(f"/worker/jobs/{job.job_id}/result",
                                              json={"status": "ok", "response": COMPLETION},
                                              headers=auth(TOKEN_A, "two"))
            assert forged_chunks.status == 409 and forged_result.status == 409
            assert not job.future.done()                            # the duplicate completed nothing
            again = await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                                      headers=auth(TOKEN_A, "one"))
            assert (await again.json())["stop"] is False            # the holder still heartbeats
            assert gateway.present("w1") and not gateway.workers["w1"].draining
            real_chunks = await client.post(f"/worker/jobs/{job.job_id}/chunks",
                                            json={"start": 0, "chunks": [chunk]}, headers=auth(TOKEN_A, "one"))
            real_result = await client.post(f"/worker/jobs/{job.job_id}/result",
                                            json={"status": "ok", "response": COMPLETION},
                                            headers=auth(TOKEN_A, "one"))
            assert real_chunks.status == 200 and real_result.status == 200
            assert (await job.future)["choices"][0]["message"]["content"] == "ok"
    asyncio.run(scenario())


def test_s4_draining_holder_hands_over_and_still_finishes_its_job():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                              headers=auth(TOKEN_A, "one"))
            first_job = await gateway.submit({"model": "qwen3.6", "messages": []})
            got = await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "one"))
            assert (await got.json())["job_id"] == first_job.job_id
            await client.post("/worker/heartbeat", json={"ready": False, "draining": True},
                              headers=auth(TOKEN_A, "one"))
            takeover = await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                                         headers=auth(TOKEN_A, "two"))
            assert (await takeover.json())["stop"] is False
            finished = await client.post(f"/worker/jobs/{first_job.job_id}/result",
                                         json={"status": "ok", "response": COMPLETION},
                                         headers=auth(TOKEN_A, "one"))
            assert finished.status == 200                           # the draining holder finishes its own job
            second_job = await gateway.submit({"model": "qwen3.6", "messages": []})
            got = await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "two"))
            assert (await got.json())["job_id"] == second_job.job_id
            done = await client.post(f"/worker/jobs/{second_job.job_id}/result",
                                     json={"status": "ok", "response": COMPLETION}, headers=auth(TOKEN_A, "two"))
            assert done.status == 200
            late = await client.post("/worker/heartbeat", json={"ready": True}, headers=auth(TOKEN_A, "one"))
            assert (await late.json())["duplicate"] is True         # and then it is the duplicate
    asyncio.run(scenario())


def test_s4_duplicate_heartbeats_do_not_keep_the_holder_alive():
    async def scenario():
        now = [1000.0]
        gateway = make_gateway(clock=lambda: now[0])
        async with TestClient(TestServer(create_app(gateway))) as client:
            await client.post("/worker/heartbeat", json={"ready": True}, headers=auth(TOKEN_A, "one"))
            now[0] = 1080.0
            refused = await client.post("/worker/heartbeat", json={"ready": True}, headers=auth(TOKEN_A, "two"))
            assert (await refused.json())["duplicate"] is True
            now[0] = 1091.0                                          # holder silent 91 s: the duplicate's beat
            takeover = await client.post("/worker/heartbeat", json={"ready": True}, headers=auth(TOKEN_A, "two"))
            assert (await takeover.json())["stop"] is False          # did not extend the holder's liveness
    asyncio.run(scenario())


def test_s4_heartbeat_ready_true_without_token_changes_nothing():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            response = await client.post("/worker/heartbeat",
                                         json={"ready": True, "loaded_model": "qwen3.6", "slots": 8})
            assert response.status == 401
            worker = gateway.workers["w1"]
            assert worker.ready is False and worker.last_seen == 0.0 and worker.slots == 1
            assert gateway.present("w1") is False
            assert gateway.status()["workers"][0]["alive"] is False
            assert await gateway.next_job("w1", 0) is None
    asyncio.run(scenario())


# ------------------------------------------------------------------ heartbeat 90 s
def test_s4_heartbeat_liveness_boundary_is_90_seconds():
    async def scenario():
        now = [1000.0]
        gateway = make_gateway(clock=lambda: now[0], heartbeat_timeout_seconds=90)
        assert gateway.claim_session("w1", "one") is True
        await gateway.heartbeat("w1", {"ready": True, "loaded_model": "qwen3.6"})
        now[0] = 1090.0
        assert gateway.status()["workers"][0]["alive"] is True and gateway.present("w1") is True
        assert gateway.claim_session("w1", "other") is False         # holder live at exactly 90 s
        now[0] = 1090.5
        assert gateway.status()["workers"][0]["alive"] is False and gateway.present("w1") is False
        assert gateway.claim_session("w1", "other") is True          # silent past 90 s: handover
        # A silent worker's running job is requeued once, then failed at the attempt cap.
        now[0] = 2000.0
        await gateway.heartbeat("w1", {"ready": True, "loaded_model": "qwen3.6"})
        job = await gateway.submit({"model": "qwen3.6", "messages": []})
        assert (await gateway.next_job("w1", 0)).job_id == job.job_id
        now[0] += 91
        gateway.reap()
        assert job.worker_id is None and not job.future.done()
        await gateway.heartbeat("w1", {"ready": True, "loaded_model": "qwen3.6"})
        assert (await gateway.next_job("w1", 0)).job_id == job.job_id
        now[0] += 91
        gateway.reap()
        with pytest.raises(GatewayError):
            job.future.result()
    asyncio.run(scenario())


def test_s4_heartbeat_payload_cannot_bloat_gateway_state():
    async def scenario():
        gateway = make_gateway()
        await gateway.heartbeat("w1", {"ready": True, "loaded_model": "m" * 100_000,
                                       "cached_models": ["x" * 5000] * 1000, "slots": 999,
                                       "version": "v" * 5000})
        worker = gateway.workers["w1"]
        assert len(worker.loaded_model) <= 200
        assert len(worker.cached_models) <= 64 and all(len(m) <= 200 for m in worker.cached_models)
        assert worker.slots == 8 and len(worker.version) <= 40
        assert len(json.dumps(gateway.status())) < 20_000
    asyncio.run(scenario())


# ------------------------------------------------------------------ stop_requested
def test_s4_stop_stays_sticky_for_the_session_that_acked_it():
    async def scenario():
        now = [1000.0]
        gateway = make_gateway(clock=lambda: now[0])
        async with TestClient(TestServer(create_app(gateway))) as client:
            await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                              headers=auth(TOKEN_A, "one"))
            job = await gateway.submit({"model": "qwen3.6", "messages": []})
            gateway.request_stop("w1")
            beat = await (await client.post("/worker/heartbeat", json={"ready": True},
                                            headers=auth(TOKEN_A, "one"))).json()
            assert beat["stop"] is True
            assert (await client.get("/worker/jobs?wait=0", headers=auth(TOKEN_A, "one"))).status == 204
            ack = await (await client.post("/worker/heartbeat", json={"ready": False, "draining": True},
                                           headers=auth(TOKEN_A, "one"))).json()
            assert ack["stop"] is True                               # the ack does not reopen the session
            flip = await (await client.post("/worker/heartbeat",
                                            json={"ready": True, "draining": False, "loaded_model": "qwen3.6"},
                                            headers=auth(TOKEN_A, "one"))).json()
            assert flip["stop"] is True                              # flipping ready again changes nothing
            assert gateway.present("w1") is False
            assert gateway.status()["workers"][0]["stop_requested"] is True
            assert (await client.get("/worker/jobs?wait=0", headers=auth(TOKEN_A, "one"))).status == 204
            assert not job.future.done()
            fresh = await (await client.post("/worker/heartbeat",
                                             json={"ready": True, "loaded_model": "qwen3.6"},
                                             headers=auth(TOKEN_A, "two"))).json()
            assert fresh["stop"] is False                            # a real restart (new session) revives it
            got = await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "two"))
            assert (await got.json())["job_id"] == job.job_id
            gateway.cancel(job)
    asyncio.run(scenario())


def test_s4_in_process_relay_stop_ack_still_revives_via_the_owner_switch():
    async def scenario():
        gateway = make_gateway()
        await gateway.heartbeat("w1", {"ready": True, "loaded_model": "qwen3.6"})   # relay beat: no session
        gateway.request_stop("w1")
        assert await gateway.next_job("w1", 0) is None
        await gateway.heartbeat("w1", {"ready": False, "draining": True})           # switched off: leaves
        await gateway.heartbeat("w1", {"ready": True, "loaded_model": "qwen3.6"})   # switched on again
        assert gateway.present("w1") is True
        job = await gateway.submit({"model": "qwen3.6", "messages": []})
        assert (await gateway.next_job("w1", 0)).job_id == job.job_id
        gateway.cancel(job)
    asyncio.run(scenario())


# ------------------------------------------------------------------ /status scan
def test_s4_status_models_and_errors_never_carry_tokens_or_digests():
    async def scenario():
        gateway = make_gateway()
        launch_token = "launch-" + "z" * 40
        gateway.set_launch_token("w1", digest(launch_token), 9_999_999_999.0)
        async with TestClient(TestServer(create_app(gateway))) as client:
            await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                              headers=auth(TOKEN_A, "one"))
            texts = [await (await client.get("/status")).text(),
                     await (await client.get("/v1/models")).text(),
                     await (await client.post("/worker/heartbeat", json={"ready": True})).text(),
                     await (await client.get("/worker/jobs?wait=0", headers=auth("x" * 32))).text(),
                     json.dumps(gateway.status())]
            status = await (await client.get("/status")).json()
        blob = "\n".join(texts)
        for secret in (TOKEN_A, TOKEN_B, digest(TOKEN_A), digest(TOKEN_B), launch_token, digest(launch_token)):
            assert secret not in blob
        assert set(status["workers"][0]) == {"worker_id", "alive", "draining", "models", "loaded_model",
                                             "cached_models", "busy", "running", "slots", "version",
                                             "stop_requested", "seconds_since_heartbeat"}
    asyncio.run(scenario())


# ------------------------------------------------------------------ per-launch token
def test_s4_launch_token_lives_max_hours_plus_30_minutes_and_dies_on_time(tmp_path):
    async def scenario():
        _config, gateway, launcher, _fake, clock = make(tmp_path)
        token = launcher._new_launch_token("kaggle-han", 2.0)
        expires = clock["now"] + 2 * 3600 + 1800
        saved = json.loads(launcher._token_file("kaggle-han").read_text(encoding="utf-8"))
        assert saved == {"digest": digest(token), "expires_at": expires}   # digest only, never the token
        assert token not in launcher._token_file("kaggle-han").read_text(encoding="utf-8")
        assert stat.S_IMODE(launcher._token_file("kaggle-han").stat().st_mode) == 0o600
        assert gateway.authenticate(f"Bearer {token}") == "kaggle-han"
        async with TestClient(TestServer(create_app(gateway))) as client:
            ok = await client.post("/worker/heartbeat", json={"ready": True}, headers=auth(token, "run1"))
            assert ok.status == 200
            clock["now"] = expires - 1
            assert gateway.authenticate(f"Bearer {token}") == "kaggle-han"
            clock["now"] = expires
            assert gateway.authenticate(f"Bearer {token}") is None          # dead on time, not a second later
            gone = await client.post("/worker/heartbeat", json={"ready": True}, headers=auth(token, "run1"))
            assert gone.status == 401
        clock["now"] = expires - 100
        second = launcher._new_launch_token("kaggle-han", 2.0)              # a new launch replaces the old token
        assert gateway.authenticate(f"Bearer {token}") is None
        assert gateway.authenticate(f"Bearer {second}") == "kaggle-han"
        return token, second, expires - 100 + 2 * 3600 + 1800
    token, second, expires = asyncio.run(scenario())

    # A gateway restart reloads a live launch token, skips an expired one, and survives a corrupt file.
    config, _gateway, _launcher, fake, clock = make(tmp_path)
    clock["now"] = expires - 50
    restarted = ModelGateway([WorkerAuth("kaggle-han", TOKEN_A, ("qwen3.6",))], clock=lambda: clock["now"])

    async def no_sleep(_seconds):
        return None

    launcher2 = KaggleLauncher(config, restarted, state_dir=tmp_path, runner=fake,
                               clock=lambda: clock["now"], command="kaggle", sleep=no_sleep)
    assert launcher2.load_tokens() == 1
    assert restarted.authenticate(f"Bearer {second}") == "kaggle-han"
    clock["now"] = expires + 10
    assert launcher2.load_tokens() == 0
    path = launcher2._token_file("kaggle-han")
    for corrupt in ({"expires_at": expires + 9999}, {"digest": 123, "expires_at": expires + 9999},
                    {"digest": digest(second), "expires_at": "soon"}, ["not", "a", "dict"]):
        path.write_text(json.dumps(corrupt), encoding="utf-8")
        assert launcher2.load_tokens() == 0                                 # skipped, never a crash


# ------------------------------------------------------------------ relay money
def _relay_gateway() -> ModelGateway:
    return ModelGateway([WorkerAuth("api", TOKEN_A, ("gpt",))])


async def _assigned_job(gateway: ModelGateway, *, stream: bool = False, **body_extra):
    await gateway.heartbeat("api", {"ready": True, "loaded_model": "gpt"})
    body = {"model": "gpt", "messages": [{"role": "user", "content": "hi"}], **body_extra}
    job = await gateway.submit(body, tag="chat", stream=stream)
    assert (await gateway.next_job("api", 0)).job_id == job.job_id
    return job


def _fake_call(monkeypatch, impl):
    calls = []

    async def fake(spec_arg, body, session, sink=None, **kwargs):
        calls.append(body)
        return await impl(sink)

    monkeypatch.setitem(relay_module.CALLS, "openai", fake)
    return calls


def test_s4_reserve_refusal_never_reaches_the_upstream(monkeypatch):
    async def scenario():
        calls = _fake_call(monkeypatch, lambda sink: _answer())
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: DAY)
        ledger.add("api", 1.0, DAY)                                          # daily cap already spent
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=1.0), gateway, ledger,
                            clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway)
        await relay.serve(job, None)
        with pytest.raises(GatewayError, match="spend cap"):
            job.future.result()
        assert calls == []                                                   # the provider was never called
        assert ledger.spent("api", DAY) == pytest.approx((1.0, 1.0))
        assert ledger.reserved("api", DAY) == (0.0, 0.0)
        # The monthly cap binds on its own even with daily room to spare.
        ledger2 = SpendLedger(clock=lambda: DAY)
        ledger2.add("api", 0.5, DAY)
        relay2 = RelayWorker(spec("https://provider.example/v1", daily_cap=100.0, monthly_cap=0.5),
                             gateway, ledger2, clock=lambda: DAY, retry_delay=0)
        job2 = await _assigned_job(gateway)
        await relay2.serve(job2, None)
        with pytest.raises(GatewayError, match="spend cap"):
            job2.future.result()
        assert calls == []
    asyncio.run(scenario())


async def _answer():
    return openai_answer()


def test_s4_parallel_reserves_never_pass_the_cap_together():
    async def scenario():
        capped = spec("https://provider.example", daily_cap=1.0, monthly_cap=1.0)
        ledger = SpendLedger(clock=lambda: DAY)

        async def one():
            await asyncio.sleep(0)
            return ledger.reserve(capped, 0.3, DAY)

        results = await asyncio.gather(*(one() for _ in range(10)))
        held = [r for r in results if r]
        assert len(held) == 3                                                # 3 x 0.3 fits, a 4th would pass 1.0
        assert ledger.reserved("api", DAY) == pytest.approx((0.9, 0.9))
        for rid in held:
            ledger.settle(rid, 0.3, DAY)
        spent = ledger.spent("api", DAY)
        assert spent == pytest.approx((0.9, 0.9)) and spent[0] <= 1.0 and spent[1] <= 1.0
        assert ledger.reserve(capped, 0.1, DAY) is not None                  # exactly at the cap is allowed
        assert ledger.reserve(capped, 0.01, DAY) is None                     # one cent past it is not
    asyncio.run(scenario())


def test_s4_settle_counts_real_usage_and_releases_the_hold(monkeypatch):
    async def scenario():
        _fake_call(monkeypatch, lambda sink: _answer())
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: DAY)
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=10.0), gateway, ledger,
                            clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway)
        await relay.serve(job, None)
        assert (await job.future)["choices"][0]["message"]["content"] == "xin chào"
        assert ledger.spent("api", DAY) == pytest.approx((0.006, 0.006))     # 1000x2 + 500x8 per million
        assert ledger.reserved("api", DAY) == (0.0, 0.0)
    asyncio.run(scenario())


def test_s4_untrustworthy_usage_settles_at_the_estimate_never_zero_or_negative(monkeypatch):
    async def scenario(usage):
        async def impl(sink):
            answer = openai_answer()
            if usage is None:
                del answer["usage"]
            else:
                answer["usage"] = usage
            return answer

        _fake_call(monkeypatch, impl)
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: DAY)
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=10.0), gateway, ledger,
                            clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway, max_tokens=1000)
        await relay.serve(job, None)
        await asyncio.wait_for(job.future, 5)                                # malformed usage must not hang the job
        return ledger.spent("api", DAY)[0], relay.spec.estimate(job.body)

    for usage in (None, {"prompt_tokens": 0, "completion_tokens": 0},
                  {"prompt_tokens": -100, "completion_tokens": -50},
                  {"prompt_tokens": 1000, "completion_tokens": -50},
                  {"prompt_tokens": 0, "completion_tokens": 500},
                  {"prompt_tokens": "abc", "completion_tokens": 10},
                  {"prompt_tokens": True, "completion_tokens": 10},
                  {"prompt_tokens": 1000, "total_tokens": 1000},
                  "garbage", 42):
        spent, estimate = asyncio.run(scenario(usage))
        assert estimate > 0 and spent == pytest.approx(estimate), usage
    # A complete report of zero generated tokens settles at the prompt's real cost.
    spent, _estimate = asyncio.run(scenario({"prompt_tokens": 1000, "completion_tokens": 0}))
    assert spent == pytest.approx(1000 * 2.0 / 1_000_000)


def test_s4_generated_then_cancelled_or_broken_settles_at_the_estimate(monkeypatch):
    chunk = {"id": "c", "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}]}

    async def run(impl):
        _fake_call(monkeypatch, impl)
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: DAY)
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=10.0, stream=True), gateway, ledger,
                            clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway, stream=True, max_tokens=1000)
        await relay.serve(job, None)
        return gateway, ledger, job, relay.spec.estimate(job.body)

    async def cancelled_after_chunk(sink):
        assert sink(chunk)
        raise RelayCancelled()

    async def cancelled_on_refused_chunk(sink):
        gateway_cancel[0]()
        if not sink(chunk):
            raise RelayCancelled()
        raise AssertionError("the refused chunk was accepted")

    async def broken_after_chunk(sink):
        assert sink(chunk)
        raise RelayError("the provider stopped", retryable=True)

    async def refused_before_anything(sink):
        raise RelayError("HTTP 429", retryable=True)

    _gateway, ledger, job, estimate = asyncio.run(run(cancelled_after_chunk))
    assert ledger.spent("api", DAY)[0] == pytest.approx(estimate)            # generated: the provider charged
    assert ledger.reserved("api", DAY) == (0.0, 0.0)

    gateway_cancel = [lambda: None]

    async def run_refused():
        _fake_call(monkeypatch, cancelled_on_refused_chunk)
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: DAY)
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=10.0, stream=True), gateway, ledger,
                            clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway, stream=True, max_tokens=1000)
        gateway_cancel[0] = lambda: gateway.cancel(job)
        await relay.serve(job, None)
        return ledger, relay.spec.estimate(job.body)

    ledger, estimate = asyncio.run(run_refused())
    assert ledger.spent("api", DAY)[0] == pytest.approx(estimate)

    _gateway, ledger, job, estimate = asyncio.run(run(broken_after_chunk))
    with pytest.raises(GatewayError):
        job.future.result()
    assert ledger.spent("api", DAY)[0] == pytest.approx(estimate)            # broke mid-answer: still charged

    _gateway, ledger, job, _estimate = asyncio.run(run(refused_before_anything))
    with pytest.raises(GatewayError):
        job.future.result()
    assert ledger.spent("api", DAY) == (0.0, 0.0)                            # refused before generating: free
    assert ledger.reserved("api", DAY) == (0.0, 0.0)


def test_s4_n_completions_are_priced_into_the_reservation(monkeypatch):
    worker = spec("https://provider.example", max_tokens=1000)
    body = {"model": "gpt", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1000}
    prompt_tokens = (len(json.dumps(body["messages"], ensure_ascii=False))
                     + len(json.dumps([], ensure_ascii=False))) // 4 + 1
    one = (prompt_tokens * 2.0 + 1000 * 8.0) / 1_000_000
    assert worker.estimate(body) == pytest.approx(one)
    assert worker.estimate({**body, "n": 4}) == pytest.approx((prompt_tokens * 2.0 + 4 * 1000 * 8.0) / 1_000_000)
    for bad_n in (0, -3, "4", True, None, 1.5):
        assert worker.estimate({**body, "n": bad_n}) == pytest.approx(one), bad_n
    capped = spec("https://provider.example", max_tokens=1000, daily_cap=one * 2)
    ledger = SpendLedger(clock=lambda: DAY)
    assert ledger.reserve(capped, capped.estimate({**body, "n": 4}), DAY) is None   # 4 answers pass a 2-answer cap

    async def scenario():
        calls = _fake_call(monkeypatch, lambda sink: _answer())
        gateway = _relay_gateway()
        relay = RelayWorker(capped, gateway, SpendLedger(clock=lambda: DAY), clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway, max_tokens=1000, n=4)
        await relay.serve(job, None)
        with pytest.raises(GatewayError, match="spend cap"):
            job.future.result()
        assert calls == []                                                   # refused before the upstream call
    asyncio.run(scenario())


def test_s4_caps_reset_at_utc_midnight_and_month_start():
    def ts(year, month, day, hour=0, minute=0):
        return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()

    async def scenario():
        now = [ts(2026, 11, 23, 23, 59)]
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: now[0])
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=1.0, monthly_cap=2.0),
                            gateway, ledger, clock=lambda: now[0])
        ledger.add("api", 1.0, now[0])
        await relay.beat()
        assert gateway.workers["api"].ready is False                         # capped: takes no jobs
        assert ledger.over_cap(relay.spec, now[0]) is not None
        now[0] = ts(2026, 11, 24, 0, 1)
        assert ledger.spent("api", now[0]) == pytest.approx((0.0, 1.0))      # day reset, month kept (UTC)
        assert ledger.over_cap(relay.spec, now[0]) is None
        await relay.beat()
        assert gateway.workers["api"].ready is True                          # and it takes jobs again
        ledger.add("api", 1.0, now[0])
        assert ledger.over_cap(relay.spec, now[0]) is not None               # monthly cap now binds
        now[0] = ts(2026, 12, 1, 0, 1)
        assert ledger.spent("api", now[0]) == (0.0, 0.0)                     # month reset on the 1st, UTC
        assert ledger.over_cap(relay.spec, now[0]) is None
    asyncio.run(scenario())


def test_s4_reservation_outlives_two_provider_timeouts():
    assert relay_module.RESERVATION_MAX_AGE >= 2 * 3600 + 60                 # two 3600 s attempts + the retry wait
    capped = spec("https://provider.example", daily_cap=10.0)
    ledger = SpendLedger(clock=lambda: DAY)
    rid = ledger.reserve(capped, 0.5, DAY)
    assert rid is not None
    assert ledger.reserved("api", DAY + 7260) == pytest.approx((0.5, 0.5))   # still held mid-second-attempt
    ledger.settle(rid, 0.4, DAY + 7260)
    assert ledger.spent("api", DAY + 7260) == pytest.approx((0.4, 0.4))


def test_s4_settle_and_release_are_idempotent():
    capped = spec("https://provider.example", daily_cap=10.0)
    ledger = SpendLedger(clock=lambda: DAY)
    rid = ledger.reserve(capped, 0.5, DAY)
    ledger.settle(rid, 0.4, DAY)
    ledger.settle(rid, 0.4, DAY)                                             # counted once
    ledger.release(rid)
    ledger.settle(None, 5.0, DAY)
    ledger.release(None)
    ledger.settle("no-such", 5.0, DAY)
    assert ledger.spent("api", DAY) == pytest.approx((0.4, 0.4))
    assert ledger.reserved("api", DAY) == (0.0, 0.0)


def test_s4_cross_midnight_reservation_settles_into_the_new_day():
    def ts(day, hour, minute):
        return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc).timestamp()

    capped = spec("https://provider.example", daily_cap=10.0, monthly_cap=10.0)
    ledger = SpendLedger(clock=lambda: ts(23, 23, 59))
    rid = ledger.reserve(capped, 0.5, ts(23, 23, 59))
    assert rid is not None
    ledger.settle(rid, 0.4, ts(24, 0, 1))
    assert ledger.spent("api", ts(23, 23, 59)) == pytest.approx((0.0, 0.4))
    assert ledger.spent("api", ts(24, 0, 1)) == pytest.approx((0.4, 0.4))


# ------------------------------------------------------------------ MAX_FAILURES
def test_s4_two_failures_stop_autostart_and_warm_until_forced_or_alive(tmp_path):
    from zoneinfo import ZoneInfo

    monday = datetime(2026, 11, 30, 8, 30, tzinfo=ZoneInfo("Asia/Bangkok")).timestamp()
    warm = {"days": [1, 2, 3, 4, 5], "from": "08:00", "to": "11:00", "min_quota_hours": 6}

    async def scenario():
        _config, gateway, launcher, fake, clock = make(
            tmp_path, launch={"kernel": "hanle/kite-worker", "warm": warm})
        state = launcher.states["kaggle-han"]
        state.failures = 2
        blocked = await launcher.wake(model="qwen3.6")
        assert blocked["failures"] == 2
        clock["now"] = monday
        await launcher.keep_warm()                                           # warm obeys the same stop
        assert not any(c[:2] == ["kernels", "push"] for c in fake.calls)
        forced = await launcher.wake(model="qwen3.6", force=True)
        assert forced["state"] == "starting"
        assert sum(c[:2] == ["kernels", "push"] for c in fake.calls) == 1
        await gateway.heartbeat("kaggle-han", {"ready": True, "loaded_model": "qwen3.6"})
        launcher.status()                                                    # alive again: the failure count resets
        assert state.failures == 0
        clock["now"] += 200                                                  # then it disconnects
        launcher.status()
        again = await launcher.wake(model="qwen3.6")
        assert again["state"] == "starting"
        assert sum(c[:2] == ["kernels", "push"] for c in fake.calls) == 2
    asyncio.run(scenario())


def test_s4_nan_and_infinite_usage_counts_settle_at_the_estimate(monkeypatch):
    async def scenario(usage):
        async def impl(sink):
            answer = openai_answer()
            answer["usage"] = usage
            return answer

        _fake_call(monkeypatch, impl)
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: DAY)
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=10.0), gateway, ledger,
                            clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway, max_tokens=1000)
        await relay.serve(job, None)
        await asyncio.wait_for(job.future, 5)
        return ledger.spent("api", DAY)[0], relay.spec.estimate(job.body)

    for usage in ({"prompt_tokens": float("nan"), "completion_tokens": 10},
                  {"prompt_tokens": 1000, "completion_tokens": float("inf")},
                  {"prompt_tokens": 1000.9, "completion_tokens": 10.2}):
        spent, estimate = asyncio.run(scenario(usage))
        if usage["prompt_tokens"] == 1000.9:
            assert spent == pytest.approx((1000 * 2.0 + 10 * 8.0) / 1_000_000)   # finite floats truncate
        else:
            assert spent == pytest.approx(estimate), usage


def test_s4_the_ledger_never_counts_negative_money():
    capped = spec("https://provider.example", daily_cap=1.0)
    ledger = SpendLedger([{"worker": "api", "usd": -5.0, "ts": DAY}], clock=lambda: DAY)
    assert ledger.spent("api", DAY) == (0.0, 0.0)                    # a negative journal line is not a credit
    ledger.add("api", -5.0, DAY)
    assert ledger.spent("api", DAY) == (0.0, 0.0)
    rid = ledger.reserve(capped, -1.0, DAY)
    assert rid is not None and ledger.reserved("api", DAY) == (0.0, 0.0)
    ledger.settle(rid, -3.0, DAY)
    assert ledger.spent("api", DAY) == (0.0, 0.0)
    assert ledger.reserve(capped, 1.0, DAY) is not None              # headroom was not inflated


def test_s4_restart_after_a_stop_the_holder_never_acked():
    async def scenario():
        now = [1000.0]
        gateway = make_gateway(clock=lambda: now[0])
        async with TestClient(TestServer(create_app(gateway))) as client:
            await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                              headers=auth(TOKEN_A, "one"))
            gateway.request_stop("w1")
            now[0] += 200                                            # the holder died without acking (Kaggle kill)
            fresh = await (await client.post("/worker/heartbeat",
                                             json={"ready": True, "loaded_model": "qwen3.6"},
                                             headers=auth(TOKEN_A, "two"))).json()
            assert fresh["stop"] is False                            # the restart is not sacrificed to the old stop
            job = await gateway.submit({"model": "qwen3.6", "messages": []})
            got = await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "two"))
            assert (await got.json())["job_id"] == job.job_id
            gateway.cancel(job)
    asyncio.run(scenario())


# ------------------------------------------------------------------ vong 3 tiep noi (agent sau daemon restart)
def test_s4_anthropic_and_responses_malformed_usage_cannot_crash_or_undercount(monkeypatch):
    from poc.kaggle_worker.relay import anthropic_to_openai, responses_to_openai

    for usage in ({"input_tokens": "abc", "output_tokens": 10},
                  {"input_tokens": 1000, "output_tokens": float("nan")},
                  {"input_tokens": True, "output_tokens": 10},
                  {"input_tokens": -5, "output_tokens": 10},
                  {"output_tokens": 10},
                  "garbage", 42, None):
        converted = anthropic_to_openai({"content": [{"type": "text", "text": "ok"}], "usage": usage}, "gpt")
        assert converted["usage"]["prompt_tokens"] == 0, usage   # untrustworthy: settles at the estimate
    good = anthropic_to_openai({"content": [], "usage": {"input_tokens": 1000, "output_tokens": 500,
                                                         "cache_read_input_tokens": 200}}, "gpt")
    assert good["usage"]["prompt_tokens"] == 1200 and good["usage"]["completion_tokens"] == 500
    for usage in ({"input_tokens": "abc", "output_tokens": 10},
                  {"input_tokens": 1000, "output_tokens": float("inf")},
                  "garbage", None):
        converted = responses_to_openai({"output": [], "usage": usage}, "gpt")
        assert converted["usage"]["prompt_tokens"] == 0, usage
    # Malformed detail blocks only lose the detail (cached counts as 0, which
    # prices the prompt at the full rate): the counts themselves still settle.
    for usage in ({"input_tokens": 1000, "output_tokens": 10, "input_tokens_details": ["x"]},
                  {"input_tokens": 1000, "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": "x"}}):
        converted = responses_to_openai({"output": [], "usage": usage}, "gpt")
        assert converted["usage"]["prompt_tokens"] == 1000, usage

    async def scenario():
        async def impl(sink):
            return anthropic_to_openai({"content": [{"type": "text", "text": "ok"}],
                                        "usage": {"input_tokens": "abc", "output_tokens": 10}}, "gpt")

        _fake_call(monkeypatch, impl)
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: DAY)
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=10.0), gateway, ledger,
                            clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway, max_tokens=1000)
        await relay.serve(job, None)
        await asyncio.wait_for(job.future, 5)                    # malformed converter usage must not hang the job
        return ledger.spent("api", DAY)[0], relay.spec.estimate(job.body), ledger.reserved("api", DAY)

    spent, estimate, reserved = asyncio.run(scenario())
    assert spent == pytest.approx(estimate) and reserved == (0.0, 0.0)


def test_s4_unexpected_provider_exception_settles_or_releases_and_finishes_the_job(monkeypatch):
    chunk = {"id": "c", "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}]}

    async def run(impl):
        _fake_call(monkeypatch, impl)
        gateway = _relay_gateway()
        ledger = SpendLedger(clock=lambda: DAY)
        relay = RelayWorker(spec("https://provider.example/v1", daily_cap=10.0, stream=True), gateway, ledger,
                            clock=lambda: DAY, retry_delay=0)
        job = await _assigned_job(gateway, stream=True, max_tokens=1000)
        await relay.serve(job, None)                             # must not raise out of serve()
        return ledger, job, relay.spec.estimate(job.body)

    async def boom_after_chunk(sink):
        assert sink(chunk)
        raise RuntimeError("converter exploded")

    async def boom_before_anything(sink):
        raise ValueError("bad provider payload")

    ledger, job, estimate = asyncio.run(run(boom_after_chunk))
    with pytest.raises(GatewayError):
        job.future.result()
    assert ledger.spent("api", DAY)[0] == pytest.approx(estimate)   # generated: still charged
    assert ledger.reserved("api", DAY) == (0.0, 0.0)

    ledger, job, _estimate = asyncio.run(run(boom_before_anything))
    with pytest.raises(GatewayError):
        job.future.result()
    assert ledger.spent("api", DAY) == (0.0, 0.0) and ledger.reserved("api", DAY) == (0.0, 0.0)


def test_s4_nan_money_never_poisons_the_ledger_or_the_cap():
    capped = spec("https://provider.example", daily_cap=1.0, monthly_cap=1.0)
    ledger = SpendLedger([{"worker": "api", "usd": float("nan"), "ts": DAY}], clock=lambda: DAY)
    assert ledger.spent("api", DAY) == (0.0, 0.0)
    assert ledger.reserve(capped, float("nan"), DAY) is None         # an unpriceable hold fails closed
    assert ledger.reserve(capped, float("inf"), DAY) is None
    rid = ledger.reserve(capped, 0.5, DAY)
    assert rid is not None
    ledger.settle(rid, float("nan"), DAY)
    assert ledger.spent("api", DAY) == (0.0, 0.0)                    # NaN settle is not a credit or a poison
    ledger.add("api", float("inf"), DAY)
    assert ledger.spent("api", DAY) == (0.0, 0.0)
    assert ledger.reserve(capped, 1.0, DAY) is not None              # headroom intact
    assert ledger.reserve(capped, 0.01, DAY) is None                 # and the cap still binds
    nan_capped = spec("https://provider.example", daily_cap=float("nan"))
    assert ledger.reserve(nan_capped, 0.01, DAY) is None             # a NaN cap fails closed, never open
    assert ledger.over_cap(nan_capped, DAY) is not None


def test_s4_reaped_and_reassigned_job_refuses_the_old_session():
    async def scenario():
        now = [1000.0]
        gateway = make_gateway(clock=lambda: now[0])
        async with TestClient(TestServer(create_app(gateway))) as client:
            await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                              headers=auth(TOKEN_A, "one"))
            job = await gateway.submit({"model": "qwen3.6", "messages": []})
            got = await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "one"))
            assert (await got.json())["job_id"] == job.job_id
            now[0] += 200                                            # holder silent: reap requeues the job
            gateway.reap()
            fresh = await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                                      headers=auth(TOKEN_A, "two"))
            assert (await fresh.json())["stop"] is False
            got = await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "two"))
            assert (await got.json())["job_id"] == job.job_id        # reassigned to the new session
            stale = await client.post(f"/worker/jobs/{job.job_id}/result",
                                      json={"status": "ok", "response": COMPLETION},
                                      headers=auth(TOKEN_A, "one"))
            assert stale.status == 409                               # the old session cannot forge the answer
            assert not job.future.done()
            done = await client.post(f"/worker/jobs/{job.job_id}/result",
                                     json={"status": "ok", "response": COMPLETION},
                                     headers=auth(TOKEN_A, "two"))
            assert done.status == 200
    asyncio.run(scenario())
