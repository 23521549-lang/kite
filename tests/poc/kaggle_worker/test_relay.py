"""Relay workers (P1 of the web + provider design): OpenAI-compatible and Anthropic providers that Kite
calls itself, the spend ledger and caps, free workers first, a task keeping its worker, kite-auto."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from poc.kaggle_worker.config import ConfigError, gateway_models, gateway_workers, validate_config
from poc.kaggle_worker.gateway import ANY_MODEL, ModelGateway, WorkerAuth, create_app
from poc.kaggle_worker.journal import Journal, summarize
from poc.kaggle_worker.relay import (RelaySpec, RelayWorker, SpendLedger, anthropic_body, anthropic_to_openai,
                                     openai_body, relay_specs)
from poc.kaggle_worker.spend_ledger import SpendStore

from tests.poc.kaggle_worker.test_launcher import raw_config

TOKEN = "k" * 32
DAY = 1795400000.0        # 2026-11-23 UTC


def fake_provider(answers: list, seen: list):
    """An upstream API: records each request (path, headers, JSON) and replies with the next answer."""
    async def handler(request: web.Request) -> web.Response:
        seen.append((request.path, dict(request.headers), await request.json()))
        status, body, *headers = answers.pop(0)
        return web.json_response(body, status=status, headers=headers[0] if headers else None)

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    app.router.add_post("/v1/messages", handler)
    return app


def sse_provider(streams: list, seen: list):
    """An Anthropic-like API that answers each request with the next list of stream events (SSE)."""
    async def handler(request: web.Request) -> web.StreamResponse:
        seen.append(await request.json())
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for event in streams.pop(0):
            await response.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_post("/v1/messages", handler)
    return app


def claude_stream(stop="tool_use"):
    """Thinking (omitted display: empty text, a signature), text, then a tool call in pieces."""
    def delta(index, **kw):
        return {"type": "content_block_delta", "index": index, "delta": kw}
    return [
        {"type": "message_start", "message": {"id": "msg_1", "content": [], "usage": {
            "input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "",
                                                                      "signature": ""}},
        delta(0, type="thinking_delta", thinking=""), delta(0, type="signature_delta", signature="c2ln"),
        {"type": "content_block_stop", "index": 0},
        {"type": "ping"},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        delta(1, type="text_delta", text="Đọc "), delta(1, type="text_delta", text="tiếp"),
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_1",
                                                                      "name": "read", "input": {}}},
        delta(2, type="input_json_delta", partial_json=""), delta(2, type="input_json_delta", partial_json='{"path": '),
        delta(2, type="input_json_delta", partial_json='"b.py"}'),
        {"type": "content_block_stop", "index": 2},
        {"type": "something_new"},
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {
            "input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 50}},
        {"type": "message_stop"}]


def openai_answer(text="xin chào", prompt=1000, completion=500):
    return {"id": "x", "object": "chat.completion", "model": "gpt-up",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}}


def spec(base_url: str, **kwargs) -> RelaySpec:
    values = dict(worker_id="api", kind="openai", base_url=base_url, api_key="sk-secret-key", models=("gpt",),
                  upstream={"gpt": "gpt-up"}, price_in=2.0, price_out=8.0, daily_cap=None, monthly_cap=None)
    values.update(kwargs)
    return RelaySpec(**values)


def test_an_openai_compatible_worker_answers_counts_the_cost_and_keeps_the_key_out_of_the_journal(tmp_path):
    async def scenario():
        seen, records = [], []
        upstream = TestServer(fake_provider([(200, openai_answer())], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("api", TOKEN, ("gpt",))])
        relay = RelayWorker(spec(str(upstream.make_url("/v1"))), gateway, SpendLedger(clock=lambda: DAY),
                            journal=lambda name, record: records.append((name, record)), clock=lambda: DAY)
        task = asyncio.create_task(relay.run(beat_every=0.05))
        async with TestClient(TestServer(create_app(gateway))) as client:
            response = await client.post("/v1/chat/completions", headers={"X-Kite-Task": "chat"}, json={
                "model": "gpt", "stream": True, "top_k": 20, "chat_template_kwargs": {},
                "messages": [{"role": "user", "content": "chào"}]})
            text = await response.text()
        task.cancel()
        await upstream.close()
        return seen, records, text, relay.ledger.spent("api", DAY)

    seen, records, text, spent = asyncio.run(scenario())
    path, headers, body = seen[0]
    assert path == "/v1/chat/completions" and headers["Authorization"] == "Bearer sk-secret-key"
    assert body["model"] == "gpt-up" and body["stream"] is False
    assert "top_k" not in body and "chat_template_kwargs" not in body       # OpenAI rejects unknown arguments
    assert "xin chào" in text and text.rstrip().endswith("data: [DONE]")  # the gateway replays it as a stream
    assert spent == pytest.approx((0.006, 0.006))                          # 1000*2/1e6 + 500*8/1e6
    spend = [r for name, r in records if name == "spend"]
    assert spend[0]["usd"] == pytest.approx(0.006) and spend[0]["upstream"] == "gpt-up"
    assert "sk-secret-key" not in json.dumps(records)


def test_anthropic_requests_and_answers_are_translated():
    body = {"model": "claude", "max_tokens": 1024, "temperature": 0.2, "top_p": 0.9, "stop": "END",
            "tool_choice": "required", "reasoning_effort": "minimal",
            "messages": [
                {"role": "system", "content": "Bạn là Kite."},
                {"role": "user", "content": [{"type": "text", "text": "đọc file"},
                                             {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}]},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"path": "a.py"}'}}]},
                {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"},
                {"role": "tool", "tool_call_id": "call_2", "content": "x"}],
            "tools": [{"type": "function", "function": {"name": "read", "description": "Đọc file",
                                                        "parameters": {"type": "object", "properties": {}}}}]}
    out = anthropic_body(spec("https://api.anthropic.com", kind="anthropic", upstream={"claude": "claude-up"},
                              models=("claude",)), body)
    assert out["model"] == "claude-up" and out["system"] == "Bạn là Kite." and out["max_tokens"] == 1024
    assert out["stop_sequences"] == ["END"]
    # Current Claude models answer 400 to sampling parameters and to a forced tool: neither is sent.
    assert not {"temperature", "top_p", "top_k", "tool_choice"} & set(out)
    assert out["output_config"] == {"effort": "low"}                 # OpenAI's "minimal" is Claude's "low"
    assert out["cache_control"] == {"type": "ephemeral"}             # automatic caching, 5 minutes
    hour = anthropic_body(spec("https://api.anthropic.com", kind="anthropic", cache_ttl="1h"), body)
    assert hour["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    for effort, sent in (("xhigh", {"effort": "xhigh"}), ("none", None), (None, None)):
        assert anthropic_body(spec("https://api.anthropic.com", kind="anthropic"),
                              {**body, "reasoning_effort": effort}).get("output_config") == sent
    assert [m["role"] for m in out["messages"]] == ["user", "assistant", "user"]   # tool results merged
    assert out["messages"][0]["content"][1]["source"] == {"type": "base64", "media_type": "image/png", "data": "QUJD"}
    assert out["messages"][1]["content"] == [{"type": "tool_use", "id": "call_1", "name": "read",
                                              "input": {"path": "a.py"}}]
    assert [b["tool_use_id"] for b in out["messages"][2]["content"]] == ["call_1", "call_2"]
    assert out["tools"][0]["input_schema"] == {"type": "object", "properties": {}}

    answer = anthropic_to_openai({"id": "msg_1", "stop_reason": "tool_use", "content": [
        {"type": "thinking", "thinking": "..."}, {"type": "text", "text": "Đọc tiếp"},
        {"type": "tool_use", "id": "tu_1", "name": "read", "input": {"path": "b.py"}}],
        "usage": {"input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 50}}, "claude")
    choice = answer["choices"][0]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] == "Đọc tiếp"
    assert choice["message"]["tool_calls"][0]["function"] == {"name": "read", "arguments": '{"path": "b.py"}'}
    assert answer["usage"] == {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050,
                               "prompt_tokens_details": {"cached_tokens": 900}, "cache_creation_input_tokens": 0}


def test_cache_reads_and_writes_are_priced_apart_and_unset_prices_err_high():
    claude = spec("https://api.anthropic.com", kind="anthropic", price_in=4.0, price_out=20.0, price_cached=0.20)
    # Anthropic: 100 fresh, 2000 written, 50000 read, 500 out (Opus 5.5 list prices).
    usage = anthropic_to_openai({"content": [], "usage": {
        "input_tokens": 100, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 50000,
        "output_tokens": 500}}, "claude")["usage"]
    assert claude.cost(usage) == pytest.approx((100 * 4 + 2000 * 5 + 50000 * 0.2 + 500 * 20) / 1e6)
    # OpenAI-style (Muse Spark 1.3): cached tokens are part of prompt_tokens.
    muse = spec("https://api.meta.ai/v1", price_in=1.25, price_out=4.25, price_cached=0.15)
    usage = {"prompt_tokens": 10000, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 8000}}
    assert muse.cost(usage) == pytest.approx((2000 * 1.25 + 8000 * 0.15 + 100 * 4.25) / 1e6)
    # No cache prices set: reads cost the input price, Anthropic writes 1.25x — never less than the bill.
    assert spec("https://x/v1", price_in=1.25, price_out=4.25).cost(usage) == pytest.approx(
        (10000 * 1.25 + 100 * 4.25) / 1e6)
    plain = spec("https://api.anthropic.com", kind="anthropic", price_in=4.0, price_out=20.0)
    assert plain.cost({"prompt_tokens": 1000, "cache_creation_input_tokens": 1000}) == pytest.approx(1000 * 5 / 1e6)
    hour = spec("https://api.anthropic.com", kind="anthropic", price_in=4.0, price_out=20.0, cache_ttl="1h")
    assert hour.cost({"prompt_tokens": 1000, "cache_creation_input_tokens": 1000}) == pytest.approx(1000 * 8 / 1e6)
    assert plain.cost({"prompt_tokens": 10, "prompt_tokens_details": None}) == pytest.approx(10 * 4 / 1e6)
    assert plain.cost(None) == 0.0
    # The hold before a call assumes the whole prompt may be written to the cache.
    body = {"messages": [{"role": "user", "content": "x" * 400}], "max_tokens": 16}
    prompt = len(json.dumps(body["messages"])) // 4 + 1
    assert plain.estimate(body) == pytest.approx((prompt * 5 + 16 * 20) / 1e6)


def test_cache_tokens_reach_the_spend_and_gateway_journals():
    from poc.kaggle_worker.journal import request_record

    async def scenario():
        seen, records = [], []
        answer = openai_answer(prompt=10000, completion=100)
        answer["usage"]["prompt_tokens_details"] = {"cached_tokens": 8000}
        upstream = TestServer(fake_provider([(200, answer)], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("api", TOKEN, ("gpt",))])
        relay = RelayWorker(spec(str(upstream.make_url("/v1")), price_cached=0.5), gateway,
                            SpendLedger(clock=lambda: DAY),
                            journal=lambda name, record: records.append((name, record)), clock=lambda: DAY)
        task = asyncio.create_task(relay.run(beat_every=0.05))
        job = await gateway.submit({"model": "gpt", "messages": [{"role": "user", "content": "hi"}]}, tag="t-1")
        result = await asyncio.wait_for(job.future, 5)
        task.cancel()
        await upstream.close()
        return records, result

    records, result = asyncio.run(scenario())
    [spend] = [r for name, r in records if name == "spend"]
    assert (spend["cached_tokens"], spend["cache_write_tokens"]) == (8000, 0)
    assert spend["usd"] == pytest.approx((2000 * 2 + 8000 * 0.5 + 100 * 8) / 1e6)
    record = request_record(job_id="j", tag="t-1", requested="gpt", model="gpt", worker="api", attempts=1,
                            created_at=0, assigned_at=0, finished_at=1, body={}, result=result, error=None)
    assert record["cached_tokens"] == 8000


def test_an_anthropic_worker_sends_its_key_and_version_header():
    async def scenario():
        seen = []
        reply = {"id": "m", "stop_reason": "end_turn", "content": [{"type": "text", "text": "OK"}],
                 "usage": {"input_tokens": 10, "output_tokens": 5}}
        upstream = TestServer(fake_provider([(200, reply)], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("claude-api", TOKEN, ("claude",))])
        records = []
        relay = RelayWorker(spec(str(upstream.make_url("")).rstrip("/"), worker_id="claude-api", kind="anthropic",
                                 models=("claude",), upstream={}), gateway, SpendLedger(),
                            journal=lambda name, record: records.append((name, record)))
        task = asyncio.create_task(relay.run(beat_every=0.05))
        job = await gateway.submit({"model": "claude", "messages": [{"role": "user", "content": "hi"}],
                                    "tools": [{"type": "function", "function": {"name": "read"}}],
                                    "tool_choice": "required"}, tag="chat")
        result = await asyncio.wait_for(job.future, 5)
        task.cancel()
        await upstream.close()
        return seen, result, records

    seen, result, records = asyncio.run(scenario())
    path, headers, body = seen[0]
    assert path == "/v1/messages" and headers["x-api-key"] == "sk-secret-key"
    assert headers["anthropic-version"] == "2026-10-21" and body["model"] == "claude"
    assert result["choices"][0]["message"]["content"] == "OK"
    # The forced tool was left out; the journal says so, because the model may then answer in text.
    assert "tool_choice" not in body and [r for n, r in records if n == "spend"][0]["tool_choice_dropped"] is True


def test_a_fast_mode_worker_asks_for_speed_fast_and_its_spend_says_which_speed_ran(tmp_path, monkeypatch, capsys):
    from poc.kaggle_worker import cli

    body = {"model": "claude", "messages": [{"role": "user", "content": "hi"}]}
    assert "speed" not in anthropic_body(spec("https://api.anthropic.com", kind="anthropic"), body)

    async def scenario():
        seen, records = [], []
        reply = {"id": "m", "stop_reason": "end_turn", "content": [{"type": "text", "text": "OK"}],
                 "usage": {"input_tokens": 1000, "output_tokens": 100, "speed": "fast"}}
        upstream = TestServer(fake_provider([(200, reply)], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("claude-fast", TOKEN, ("claude-fast",))])
        relay = RelayWorker(spec(str(upstream.make_url("")).rstrip("/"), worker_id="claude-fast", kind="anthropic",
                                 models=("claude-fast",), upstream={"claude-fast": "claude-opus-5-5"},
                                 price_in=8.0, price_out=40.0, speed="fast"),
                            gateway, SpendLedger(), journal=lambda name, record: records.append((name, record)))
        task = asyncio.create_task(relay.run(beat_every=0.05))
        job = await gateway.submit({**body, "model": "claude-fast"}, tag="chat")
        await asyncio.wait_for(job.future, 5)
        task.cancel()
        await upstream.close()
        return seen, records

    seen, records = asyncio.run(scenario())
    assert seen[0][2]["speed"] == "fast" and seen[0][2]["model"] == "claude-opus-5-5"
    [spend] = [r for name, r in records if name == "spend"]
    assert spend["speed"] == "fast" and spend["usd"] == pytest.approx((1000 * 8 + 100 * 40) / 1e6)
    # In the config only for Anthropic; kite worker add-api --fast writes it.
    raw = raw_config(tmp_path)
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 40 + "\n")
    raw["providers"].append(relay_provider(tmp_path, kind="anthropic", base_url=None, upstream={}, speed="fast"))
    assert relay_specs(validate_config(raw))[0].speed == "fast"
    for bad in ({"speed": "fast"}, {"kind": "anthropic", "base_url": None, "upstream": {}, "speed": "turbo"}):
        raw["providers"][-1] = relay_provider(tmp_path, **bad)
        with pytest.raises(ConfigError, match="speed is standard or fast"):
            validate_config(raw)
    raw["providers"][-1] = relay_provider(tmp_path, protocol="responses")        # 19d: off unless set
    assert relay_specs(validate_config(raw))[0].protocol == "responses"
    for bad in ({"protocol": "grpc"}, {"kind": "anthropic", "base_url": None, "upstream": {}, "protocol": "responses"}):
        raw["providers"][-1] = relay_provider(tmp_path, **bad)
        with pytest.raises(ConfigError, match="protocol is chat or responses"):
            validate_config(raw)
    raw["providers"].pop()
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "sk-ant-new")
    assert cli.main(["--config", str(path), "worker", "add-api", "claude-fast", "--kind", "anthropic", "--model",
                     "claude-opus-5.5-fast=claude-opus-5-5", "--price-in", "8", "--price-out", "40",
                     "--price-cached", "0.4", "--daily-cap", "2", "--fast"]) == 0
    capsys.readouterr()
    assert json.loads(path.read_text())["providers"][-1]["relay"]["speed"] == "fast"
    assert cli.main(["--config", str(path), "worker", "add-api", "meta-r", "--kind", "openai", "--base-url",
                     "https://api.meta.ai/v1", "--model", "muse-spark-r=muse-spark-1.3", "--daily-cap", "2",
                     "--stream", "--responses"]) == 0
    capsys.readouterr()
    assert json.loads(path.read_text())["providers"][-1]["relay"]["protocol"] == "responses"


def test_a_streamed_claude_answer_reaches_the_client_piece_by_piece_and_is_counted_whole():
    from poc.kaggle_worker.relay import anthropic_call

    async def scenario():
        seen, records = [], []
        upstream = TestServer(sse_provider([claude_stream(), claude_stream("model_context_window_exceeded")], seen))
        await upstream.start_server()
        base = str(upstream.make_url("")).rstrip("/")
        gateway = ModelGateway([WorkerAuth("claude-api", TOKEN, ("claude",))])
        claude = spec(base, worker_id="claude-api", kind="anthropic", models=("claude",), upstream={}, stream=True,
                      price_in=4.0, price_out=20.0, price_cached=0.2)
        relay = RelayWorker(claude, gateway, SpendLedger(clock=lambda: DAY), clock=lambda: DAY,
                            journal=lambda name, record: records.append((name, record)))
        task = asyncio.create_task(relay.run(beat_every=0.05))
        async with TestClient(TestServer(create_app(gateway))) as client:
            response = await client.post("/v1/chat/completions", headers={"X-Kite-Task": "t-1"}, json={
                "model": "claude", "stream": True, "messages": [{"role": "user", "content": "đọc"}]})
            text = await response.text()
        task.cancel()
        import aiohttp
        async with aiohttp.ClientSession() as session:
            pieces = []
            answer = await anthropic_call(claude, {"model": "claude", "messages": []}, session,
                                          lambda chunk: pieces.append(chunk) or True)
        await upstream.close()
        return seen, records, text, answer, pieces

    seen, records, text, answer, pieces = asyncio.run(scenario())
    assert seen[0]["stream"] is True
    chunks = [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data: {")]
    deltas = [c["choices"][0]["delta"] for c in chunks]
    assert "".join(d.get("content") or "" for d in deltas) == "Đọc tiếp"
    calls = [call for d in deltas for call in d.get("tool_calls") or []]
    assert calls[0]["id"] == "toolu_1" and "".join(c["function"]["arguments"] for c in calls) == '{"path": "b.py"}'
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls" and chunks[-1]["usage"]["prompt_tokens"] == 1000
    assert text.rstrip().endswith("data: [DONE]") and "c2ln" not in text        # the signature stays in Kite
    [spend] = [r for name, r in records if name == "spend"]
    assert (spend["prompt_tokens"], spend["completion_tokens"], spend["cached_tokens"]) == (1000, 50, 900)
    assert spend["usd"] == pytest.approx((100 * 4 + 900 * 0.2 + 50 * 20) / 1e6)
    # The whole message: what a non-streamed answer would have been (finish "length" past the window).
    assert answer["choices"][0]["finish_reason"] == "length"
    assert answer["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] == '{"path": "b.py"}'
    assert pieces[-1]["usage"]["completion_tokens"] == 50


def test_a_claude_stream_that_breaks_after_the_first_piece_is_not_retried():
    async def scenario():
        seen = []
        broken = claude_stream()[:8] + [{"type": "error", "error": {"type": "overloaded_error",
                                                                     "message": "Overloaded"}}]
        upstream = TestServer(sse_provider([broken, claude_stream()], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("claude-api", TOKEN, ("claude",))])
        relay = RelayWorker(spec(str(upstream.make_url("")).rstrip("/"), worker_id="claude-api", kind="anthropic",
                                 models=("claude",), upstream={}, stream=True), gateway, SpendLedger(), retry_delay=0)
        task = asyncio.create_task(relay.run(beat_every=0.05))
        job = await gateway.submit({"model": "claude", "messages": []}, tag="chat", stream=True)
        with pytest.raises(Exception) as caught:
            await asyncio.wait_for(job.future, 5)
        task.cancel()
        await upstream.close()
        return len(seen), str(caught.value)

    calls, error = asyncio.run(scenario())
    assert calls == 1 and "Overloaded" in error


def test_a_claude_stream_closed_before_its_end_is_an_error_not_an_answer():
    from poc.kaggle_worker.relay import RelayError, anthropic_call

    async def scenario():
        import aiohttp

        upstream = TestServer(sse_provider([claude_stream()[:-2]], []))         # no message_delta, no stop
        await upstream.start_server()
        claude = spec(str(upstream.make_url("")).rstrip("/"), kind="anthropic", stream=True)
        try:
            async with aiohttp.ClientSession() as session:
                with pytest.raises(RelayError, match="ended in the middle") as caught:
                    await anthropic_call(claude, {"model": "claude", "messages": []}, session, lambda chunk: True)
            return caught.value.retryable
        finally:
            await upstream.close()

    assert asyncio.run(scenario()) is False              # the client already has part of it


def test_thinking_memory_finds_a_turn_by_its_tool_calls_or_text_and_forgets_idle_ones():
    from poc.kaggle_worker.relay import ThinkingMemory

    now = [0.0]
    memory = ThinkingMemory(ttl=60, size=2, clock=lambda: now[0])
    thinking = {"type": "thinking", "thinking": "", "signature": "c2ln"}
    tool_turn = [thinking, {"type": "text", "text": "Đọc"}, {"type": "tool_use", "id": "tu_1", "name": "read",
                                                              "input": {}}]
    memory.remember(tool_turn)
    memory.remember([{"type": "text", "text": "không có thinking"}])            # nothing to keep
    memory.remember([thinking, {"type": "text", "text": "Xong."}])
    assert memory.recall({"role": "assistant", "content": "Đọc", "tool_calls": [{"id": "tu_1"}]}) == tool_turn
    assert memory.recall({"role": "assistant", "content": [{"type": "text", "text": "Xong."}]})[1]["text"] == "Xong."
    assert memory.recall({"role": "assistant", "content": "không có thinking"}) is None
    assert memory.recall({"role": "assistant", "content": "", "tool_calls": [{"id": "tu_1"}, {"id": "tu_2"}]}) is None
    now[0] = 50
    assert memory.recall({"role": "assistant", "content": "Đọc", "tool_calls": [{"id": "tu_1"}]})   # its hour restarts
    now[0] = 100                                     # 50 s after its last use: kept; "Xong." is 100 s old: gone
    assert memory.recall({"role": "assistant", "content": "Đọc", "tool_calls": [{"id": "tu_1"}]})
    assert memory.recall({"role": "assistant", "content": "Xong."}) is None
    memory.remember([thinking, {"type": "tool_use", "id": "tu_2"}])
    memory.remember([thinking, {"type": "tool_use", "id": "tu_3"}])             # size 2: the oldest goes
    assert memory.recall({"role": "assistant", "tool_calls": [{"id": "tu_1"}]}) is None


def test_claudes_thinking_goes_back_unchanged_in_the_tool_loop_and_never_into_the_journal():
    async def scenario():
        seen, records = [], []
        first = {"id": "m1", "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5},
                 "content": [{"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
                             {"type": "redacted_thinking", "data": "cmVkYWN0ZWQ="},
                             {"type": "tool_use", "id": "toolu_9", "name": "read", "input": {"path": "a.py"}}]}
        done = {"id": "m2", "stop_reason": "end_turn", "usage": {"input_tokens": 20, "output_tokens": 5},
                "content": [{"type": "text", "text": "Xong"}]}
        upstream = TestServer(fake_provider([(200, first), (200, done)], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("claude-api", TOKEN, ("claude",))])
        relay = RelayWorker(spec(str(upstream.make_url("")).rstrip("/"), worker_id="claude-api", kind="anthropic",
                                 models=("claude",), upstream={}, keep_thinking=True), gateway, SpendLedger(),
                            journal=lambda name, record: records.append((name, record)))
        task = asyncio.create_task(relay.run(beat_every=0.05))
        ask = [{"role": "user", "content": "đọc a.py"}]
        job = await gateway.submit({"model": "claude", "messages": ask}, tag="t-1")
        answer = (await asyncio.wait_for(job.future, 5))["choices"][0]["message"]
        job = await gateway.submit({"model": "claude", "messages": ask + [
            answer, {"role": "tool", "tool_call_id": "toolu_9", "content": "print(1)"}]}, tag="t-1")
        await asyncio.wait_for(job.future, 5)
        task.cancel()
        await upstream.close()
        return seen, records, answer

    seen, records, answer = asyncio.run(scenario())
    assert "c2lnbmF0dXJl" not in json.dumps(answer)                  # the client never sees the signature
    for _path, headers, body in seen:
        assert headers["anthropic-beta"] == "thinking-binding-controls-2026-08-01"
        assert body["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assistant = seen[1][2]["messages"][1]
    assert assistant == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
        {"type": "redacted_thinking", "data": "cmVkYWN0ZWQ="},
        {"type": "tool_use", "id": "toolu_9", "name": "read", "input": {"path": "a.py"}}]}
    assert "c2lnbmF0dXJl" not in json.dumps(records)


def test_without_keep_thinking_claude_turns_are_rebuilt_as_before():
    plain = spec("https://api.anthropic.com", kind="anthropic", models=("claude",), upstream={})
    body = anthropic_body(plain, {"model": "claude", "messages": [{"role": "user", "content": "hi"}]})
    assert "thinking" not in body


def responses_provider(answers: list, seen: list):
    """A Responses API: records each request's JSON; answers with the next JSON, or a list of SSE events."""
    async def handler(request: web.Request) -> web.StreamResponse:
        seen.append(await request.json())
        answer = answers.pop(0)
        if isinstance(answer, dict):
            return web.json_response(answer)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for event in answer:
            await response.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_post("/v1/responses", handler)
    return app


MUSE_TURN = {"id": "resp_1", "status": "completed", "output": [
    {"type": "reasoning", "id": "rs_1", "status": "completed", "summary": [], "content": [],
     "encrypted_content": "ZW5jcnlwdGVk"},
    {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read", "arguments": '{"path": "a.py"}',
     "status": "completed"}],
    "usage": {"input_tokens": 1000, "output_tokens": 60, "input_tokens_details": {"cached_tokens": 800},
              "output_tokens_details": {"reasoning_tokens": 40}}}


def test_the_responses_protocol_sends_muses_reasoning_back_each_turn_and_never_to_the_client_or_journal():
    from poc.kaggle_worker.relay import responses_body

    tools = [{"type": "function", "function": {"name": "read", "description": "đọc", "parameters": {"type": "object"}}}]
    body = responses_body(spec("https://api.meta.ai/v1", upstream={"gpt": "muse-spark-1.3"}, max_tokens=8192), {
        "model": "gpt", "max_tokens": 100000, "reasoning_effort": "medium", "prompt_cache_key": "kite-agent",
        "tools": tools, "tool_choice": "required", "stop": ["x"], "messages": [
            {"role": "system", "content": "Bạn là agent"},
            {"role": "user", "content": [{"type": "text", "text": "xem ảnh"},
                                         {"type": "image_url", "image_url": {"url": "https://x/a.png"}}]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_0", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_0", "content": "ok"}]})
    assert body["input"] == [
        {"role": "system", "content": [{"type": "input_text", "text": "Bạn là agent"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "xem ảnh"},
                                     {"type": "input_image", "image_url": "https://x/a.png"}]},
        {"type": "function_call", "call_id": "call_0", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_0", "output": "ok"}]
    assert (body["model"], body["store"], body["include"], body["max_output_tokens"]) == (
        "muse-spark-1.3", False, ["reasoning.encrypted_content"], 8192)
    assert body["reasoning"] == {"effort": "medium"} and body["prompt_cache_key"] == "kite-agent"
    assert body["tools"] == [{"type": "function", "name": "read", "description": "đọc",
                              "parameters": {"type": "object"}}]
    assert "tool_choice" not in body and "stop" not in body                   # only auto; stop is not implemented

    def text_events(text):
        item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
        return [{"type": "response.created", "response": {"id": "resp_3"}},
                {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning"}},
                {"type": "response.output_item.added", "output_index": 1, "item": {**item, "content": []}},
                {"type": "response.output_text.delta", "output_index": 1, "delta": text[:3]},
                {"type": "response.output_text.delta", "output_index": 1, "delta": text[3:]},
                {"type": "response.output_item.done", "output_index": 1, "item": item},
                {"type": "response.completed", "response": {"id": "resp_3", "status": "completed", "output": [
                    {"type": "reasoning", "id": "rs_3", "summary": [], "encrypted_content": "dGhpcmQ="}, item],
                    "usage": {"input_tokens": 1200, "output_tokens": 30}}}]

    async def scenario():
        seen, records = [], []
        done = {"id": "resp_2", "status": "completed", "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Xong"}]}],
            "usage": {"input_tokens": 1100, "output_tokens": 5}}
        upstream = TestServer(responses_provider([MUSE_TURN, done, text_events("Đã đọc")], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("meta", TOKEN, ("muse",)), WorkerAuth("meta-s", "s" * 32, ("muse-s",))])
        base = str(upstream.make_url("/v1"))
        relays = [RelayWorker(spec(base, worker_id="meta", models=("muse",), upstream={"muse": "muse-spark-1.3"},
                                   price_in=1.25, price_out=4.25, price_cached=0.15, protocol="responses"),
                              gateway, SpendLedger(), journal=lambda name, record: records.append((name, record))),
                  RelayWorker(spec(base, worker_id="meta-s", models=("muse-s",), upstream={}, stream=True,
                                   protocol="responses"), gateway, SpendLedger())]
        tasks = [asyncio.create_task(relay.run(beat_every=0.05)) for relay in relays]
        ask = [{"role": "user", "content": "đọc a.py"}]
        job = await gateway.submit({"model": "muse", "messages": ask, "tools": tools}, tag="t-1")
        first = await asyncio.wait_for(job.future, 5)
        job = await gateway.submit({"model": "muse", "tools": tools, "messages": ask + [
            first["choices"][0]["message"], {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"}]},
            tag="t-1")
        await asyncio.wait_for(job.future, 5)
        async with TestClient(TestServer(create_app(gateway))) as client:
            response = await client.post("/v1/chat/completions", json={
                "model": "muse-s", "stream": True, "messages": [{"role": "user", "content": "đọc"}]})
            text = await response.text()
        for task in tasks:
            task.cancel()
        await upstream.close()
        return seen, records, first, text

    seen, records, first, text = asyncio.run(scenario())
    message = first["choices"][0]["message"]
    assert first["choices"][0]["finish_reason"] == "tool_calls" and message["tool_calls"] == [
        {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"path": "a.py"}'}}]
    assert "ZW5jcnlwdGVk" not in json.dumps(first)                     # the reasoning stays in Kite
    # The second turn carries the first one as the API sent it: its reasoning whole, then its tool call.
    assert seen[1]["input"][1:] == [
        {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "ZW5jcnlwdGVk"},
        {"type": "function_call", "call_id": "call_1", "name": "read", "arguments": '{"path": "a.py"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "print(1)"}]
    spends = [r for name, r in records if name == "spend"]
    assert (spends[0]["prompt_tokens"], spends[0]["cached_tokens"], spends[0]["completion_tokens"]) == (1000, 800, 60)
    assert spends[0]["usd"] == pytest.approx((200 * 1.25 + 800 * 0.15 + 60 * 4.25) / 1e6)
    assert "ZW5jcnlwdGVk" not in json.dumps(records)
    # Streamed: the text reaches the client in pieces, and the answer ends with the usage.
    assert seen[2]["stream"] is True
    chunks = [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data: {")]
    assert "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks) == "Đã đọc"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop" and chunks[-1]["usage"]["prompt_tokens"] == 1200
    assert "dGhpcmQ=" not in text


def test_a_responses_stream_with_whole_tool_arguments_or_cut_short_still_answers_right():
    from poc.kaggle_worker.relay import RelayError, responses_call

    call = {"type": "function_call", "call_id": "call_7", "name": "read", "arguments": '{"path": "b.py"}'}
    piece = {"type": "function_call", "call_id": "call_8", "name": "grep", "arguments": '{"q": "x"}'}
    # One call announced and its arguments in pieces (the usual way), one whose arguments come only whole.
    whole = [{"type": "response.created"},
             {"type": "response.output_item.added", "output_index": 0, "item": {**piece, "arguments": ""}},
             {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"q": '},
             {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '"x"}'},
             {"type": "response.output_item.done", "output_index": 0, "item": piece},
             {"type": "response.output_item.done", "output_index": 1, "item": call},
             {"type": "response.incomplete", "response": {"status": "incomplete", "output": [piece, call],
                                                          "incomplete_details": {"reason": "max_output_tokens"},
                                                          "usage": {"input_tokens": 5, "output_tokens": 9}}}]
    cut = [{"type": "response.created"}, {"type": "response.output_text.delta", "output_index": 0, "delta": "Đọ"}]

    async def scenario():
        seen = []
        upstream = TestServer(responses_provider([whole, cut], seen))
        await upstream.start_server()
        muse = spec(str(upstream.make_url("/v1")), stream=True, protocol="responses")
        import aiohttp
        async with aiohttp.ClientSession() as session:
            pieces = []
            answer = await responses_call(muse, {"model": "gpt", "messages": []}, session,
                                          lambda chunk: pieces.append(chunk) or True)
            try:
                await responses_call(muse, {"model": "gpt", "messages": []}, session, lambda chunk: True)
                error = None
            except RelayError as exc:
                error = exc
        await upstream.close()
        return answer, pieces, error

    answer, pieces, error = asyncio.run(scenario())
    calls = [c for p in pieces for c in p["choices"][0]["delta"].get("tool_calls") or []]
    by_index = {}
    for c in calls:
        by_index.setdefault(c["index"], {"id": c.get("id"), "arguments": ""})["arguments"] += c["function"]["arguments"]
    assert by_index == {0: {"id": "call_8", "arguments": '{"q": "x"}'}, 1: {"id": "call_7", "arguments": '{"path": "b.py"}'}}
    assert answer["choices"][0]["finish_reason"] == "tool_calls"
    assert [c["id"] for c in answer["choices"][0]["message"]["tool_calls"]] == ["call_8", "call_7"]
    assert error is not None and "middle of the answer" in str(error) and not error.retryable   # text was sent


def test_a_worker_at_its_cap_stops_taking_jobs_another_takes_them_and_the_owner_is_told_once():
    async def scenario():
        told, records = [], []
        ledger = SpendLedger([{"worker": "api", "usd": 0.99, "ts": DAY}], clock=lambda: DAY)
        gateway = ModelGateway([WorkerAuth("api", TOKEN, ("gpt",)), WorkerAuth("other", "o" * 32, ("gpt",))])
        relay = RelayWorker(spec("https://x.invalid/v1", daily_cap=1.0), gateway, ledger, clock=lambda: DAY,
                            notify=lambda title, message, **kw: told.append(title),
                            journal=lambda name, record: records.append(record))
        await relay.beat()
        assert relay.capped is None and gateway.workers["api"].ready
        ledger.add("api", 0.02, DAY)          # 1.01 USD today
        await relay.beat()
        await relay.beat()
        await gateway.heartbeat("other", {"ready": True, "loaded_model": "gpt"})
        job = await gateway.submit({"model": "gpt", "messages": []}, tag="t1")
        taken_by_api = await gateway.next_job("api", 0)
        taken_by_other = await gateway.next_job("other", 0)
        gateway.cancel(job)
        tomorrow = RelayWorker(relay.spec, gateway, ledger, clock=lambda: DAY + 86400)
        await tomorrow.beat()
        return told, records, taken_by_api, taken_by_other, relay.capped, gateway.workers["api"].ready

    told, records, by_api, by_other, capped, ready_tomorrow = asyncio.run(scenario())
    assert by_api is None and by_other is not None
    assert told == ["Kite: worker api hết hạn mức"] and "1.01/1.00 USD hôm nay" in capped
    assert [r["event"] for r in records] == ["capped"] and ready_tomorrow


def test_a_free_worker_goes_first_and_a_task_keeps_its_worker():
    async def scenario():
        now = [1000.0]
        gateway = ModelGateway([WorkerAuth("kaggle", TOKEN, ("gpt", "qwen")), WorkerAuth("api", "p" * 32, ("gpt",))],
                               clock=lambda: now[0])
        gateway.paid = {"api"}
        await gateway.heartbeat("kaggle", {"ready": True, "loaded_model": "gpt"})
        await gateway.heartbeat("api", {"ready": True, "loaded_model": "gpt", "slots": 4})
        first = await gateway.submit({"model": "gpt", "messages": []}, tag="chat-20261123-aa01")
        paid_early = await gateway.next_job("api", 0)               # the free worker could take it
        now[0] += 6
        paid_later = await gateway.next_job("api", 0)               # nobody did: the paid one may
        assert paid_later is first
        gateway.complete("api", first.job_id, {"status": "ok", "response": {"choices": []}})
        second = await gateway.submit({"model": "gpt", "messages": []}, tag="chat-20261123-aa01")
        by_kaggle = await gateway.next_job("kaggle", 0)              # the task stays on "api"
        by_api = await gateway.next_job("api", 0)
        gateway.complete("api", second.job_id, {"status": "ok", "response": {"choices": []}})
        await gateway.heartbeat("api", {"ready": False})             # out of quota: the task moves
        third = await gateway.submit({"model": "gpt", "messages": []}, tag="chat-20261123-aa01")
        moved = await gateway.next_job("kaggle", 0)
        gateway.cancel(third)
        return paid_early, by_kaggle, by_api is second, moved is third

    paid_early, by_kaggle, stayed, moved = asyncio.run(scenario())
    assert paid_early is None and by_kaggle is None and stayed and moved


def test_kite_auto_goes_to_any_free_worker_which_answers_with_its_own_model():
    async def scenario():
        gateway = ModelGateway([WorkerAuth("kaggle", TOKEN, ("qwen3.6",)), WorkerAuth("api", "p" * 32, ("gpt",))])
        assert gateway.no_worker_note(ANY_MODEL).startswith("Chưa có worker nào đang bật")
        await gateway.heartbeat("api", {"ready": True, "loaded_model": "gpt"})
        assert gateway.no_worker_note(ANY_MODEL) is None
        job = await gateway.submit({"model": ANY_MODEL, "messages": []}, tag="chat-20261123-bb02")
        taken = await gateway.next_job("api", 0)
        gateway.cancel(job)
        return taken

    taken = asyncio.run(scenario())
    assert taken.model == "gpt" and taken.body["model"] == "gpt"


def test_a_retryable_error_is_tried_once_more_then_the_request_fails_with_the_worker_named():
    async def scenario():
        seen = []
        upstream = TestServer(fake_provider([(503, {"error": "busy"}), (429, {"error": "slow down"})], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("api", TOKEN, ("gpt",))])
        relay = RelayWorker(spec(str(upstream.make_url("/v1"))), gateway, SpendLedger(), retry_delay=0)
        task = asyncio.create_task(relay.run(beat_every=0.05))
        job = await gateway.submit({"model": "gpt", "messages": []}, tag="chat")
        with pytest.raises(Exception) as caught:
            await asyncio.wait_for(job.future, 5)
        task.cancel()
        await upstream.close()
        return len(seen), str(caught.value)

    calls, error = asyncio.run(scenario())
    assert calls == 2 and error.startswith("api: HTTP 429")


def test_retry_after_is_followed_up_to_a_minute_and_a_longer_wait_fails_at_once():
    async def scenario(wait: str):
        seen = []
        upstream = TestServer(fake_provider([(429, {"error": "slow"}, {"retry-after": wait}),
                                             (200, openai_answer())], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("api", TOKEN, ("gpt",))])
        # retry_delay 30 s: only the provider's 0 s lets the retry come inside the test's 5 s.
        relay = RelayWorker(spec(str(upstream.make_url("/v1"))), gateway, SpendLedger(), retry_delay=30)
        task = asyncio.create_task(relay.run(beat_every=0.05))
        job = await gateway.submit({"model": "gpt", "messages": []}, tag="chat")
        try:
            outcome = (await asyncio.wait_for(job.future, 5))["choices"][0]["message"]["content"]
        except Exception as exc:
            outcome = str(exc)
        task.cancel()
        await upstream.close()
        return len(seen), outcome

    assert asyncio.run(scenario("0")) == (2, "xin chào")
    calls, outcome = asyncio.run(scenario("120"))
    assert calls == 1 and outcome.startswith("api: HTTP 429")


@pytest.mark.parametrize("status, error", [
    (429, {"type": "rate_limit_error", "message": "You have reached your API usage limits: ...",
           "details": {"error_code": "enforced_spend_limit_reached"}}),
    (400, {"type": "invalid_request_error",
           "message": "You have reached your specified workspace API usage limits. You will regain access on ..."}),
])
def test_the_providers_own_spend_limit_is_not_retried_and_stops_the_worker_until_tomorrow(status, error):
    import aiohttp

    async def scenario():
        seen, told = [], []
        now = [DAY]
        upstream = TestServer(fake_provider([(status, {"type": "error", "error": error})], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("claude-api", TOKEN, ("claude",))])
        relay = RelayWorker(spec(str(upstream.make_url("")).rstrip("/"), worker_id="claude-api", kind="anthropic",
                                 models=("claude",), upstream={}), gateway, SpendLedger(clock=lambda: now[0]),
                            notify=lambda title, message, **kw: told.append(message), clock=lambda: now[0],
                            retry_delay=0)
        await relay.beat()
        job = await gateway.submit({"model": "claude", "messages": [{"role": "user", "content": "hi"}]}, tag="chat")
        async with aiohttp.ClientSession() as session:
            await relay.serve(await gateway.next_job("claude-api", 1), session)
        with pytest.raises(Exception, match="HTTP"):
            await asyncio.wait_for(job.future, 5)
        stopped = not gateway.workers["claude-api"].ready
        await relay.beat()                                       # still capped: no second message
        now[0] += 86400
        await relay.beat()
        await upstream.close()
        return len(seen), told, stopped, gateway.workers["claude-api"].ready

    calls, told, stopped, ready_tomorrow = asyncio.run(scenario())
    assert calls == 1 and stopped and ready_tomorrow
    assert len(told) == 1 and "hết hạn mức chi" in told[0]


def relay_provider(tmp_path: Path, **relay) -> dict:
    (tmp_path / "secrets").mkdir(exist_ok=True)
    (tmp_path / "secrets" / "api_key_openrouter").write_text("sk-or-secret\n")
    return {"id": "openrouter", "adapter": "relay", "enabled": True, "model": "gpt", "models": ["claude"],
            "capabilities": ["coding"], "quota": {"gpu_seconds": 0, "concurrency": 3},
            "secrets": {"api_key": f"file:{tmp_path / 'secrets' / 'api_key_openrouter'}"},
            "relay": {"kind": "openai", "base_url": "https://openrouter.ai/api/v1",
                      "upstream": {"gpt": "openai/gpt-5-mini"}, "price": {"input": 0.25, "output": 2},
                      "caps": {"daily_usd": 1, "monthly_usd": 10}, **relay}}


def test_relay_providers_in_the_config(tmp_path):
    raw = raw_config(tmp_path)
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 40 + "\n")
    raw["providers"].append(relay_provider(tmp_path))
    config = validate_config(raw)
    [relay] = relay_specs(config)
    assert (relay.worker_id, relay.kind, relay.api_key, relay.slots) == ("openrouter", "openai", "sk-or-secret", 3)
    assert relay.upstream_model("gpt") == "openai/gpt-5-mini" and relay.upstream_model("claude") == "claude"
    assert (relay.price_in, relay.price_out, relay.daily_cap, relay.monthly_cap) == (0.25, 2.0, 1.0, 10.0)
    workers = {w.worker_id: w for w in gateway_workers(config)}
    assert set(workers) == {"kaggle-han", "openrouter"} and len(workers["openrouter"].token) >= 24
    assert {"gpt", "claude"} <= set(gateway_models(config))

    raw["providers"][-1] = relay_provider(tmp_path, price={"input": 1.25, "output": 4.25, "cached": 0.15})
    [relay] = relay_specs(validate_config(raw))
    assert (relay.price_cached, relay.price_cache_write) == (0.15, None)
    assert (relay.stream, relay.max_tokens) == (False, 8192)
    raw["providers"][-1] = relay_provider(tmp_path, kind="anthropic", base_url=None, upstream={})
    [relay] = relay_specs(validate_config(raw))
    assert (relay.stream, relay.max_tokens, relay.keep_thinking) == (True, 32768, True)   # Claude 5.5 defaults
    raw["providers"][-1] = relay_provider(tmp_path, kind="anthropic", base_url=None, upstream={}, stream=False,
                                          cache_ttl="1h")
    [relay] = relay_specs(validate_config(raw))
    assert (relay.stream, relay.cache_ttl) == (False, "1h")
    for bad in ({"kind": "anthropic", "base_url": None, "upstream": {}, "cache_ttl": "2h"}, {"cache_ttl": "1h"}):
        raw["providers"][-1] = relay_provider(tmp_path, **bad)
        with pytest.raises(ConfigError, match="cache_ttl is 5m or 1h"):
            validate_config(raw)
    for bad in ({"kind": "anthropic", "base_url": None, "upstream": {}, "keep_thinking": "no"},
                {"keep_thinking": True}):
        raw["providers"][-1] = relay_provider(tmp_path, **bad)
        with pytest.raises(ConfigError, match="keep_thinking is true or false, for Anthropic"):
            validate_config(raw)
    for bad, message in (({"base_url": "http://openrouter.ai/v1"}, "must use https"),
                         ({"price": {"input": 1, "cached": -1}}, "non-negative"),
                         ({"price": {"input": 1, "cache_read": 1}}, "price takes input/output/cached/cache_write"),
                         ({"kind": "gemini"}, "kind must be openai or anthropic"),
                         ({"upstream": {"other": "x"}}, "not one of this provider's models"),
                         ({"price": {"input": -1}}, "non-negative"),
                         ({"timeout_seconds": 0}, "between 1 and 3600")):
        raw["providers"][-1] = relay_provider(tmp_path, **bad)
        with pytest.raises(ConfigError, match=message):
            validate_config(raw)
    raw["providers"][-1] = relay_provider(tmp_path, base_url="http://127.0.0.1:11434/v1")   # Ollama here: fine
    validate_config(raw)
    anthropic = relay_provider(tmp_path, kind="anthropic", base_url=None, upstream={})
    anthropic["secrets"] = {}
    raw["providers"][-1] = anthropic
    with pytest.raises(ConfigError, match="Anthropic needs secrets.api_key"):
        validate_config(raw)


def test_the_journal_summary_shows_spend_per_worker(tmp_path):
    journal = Journal(tmp_path / "journal")
    for usd in (0.5, 0.25):
        journal.write("spend", {"ts": 1795400000.0, "worker": "openrouter", "usd": usd,
                                "prompt_tokens": 100, "completion_tokens": 10})
    spend = summarize(journal)["spend"]
    assert spend == {"openrouter": {"usd": 0.75, "requests": 2, "prompt_tokens": 200, "completion_tokens": 20}}


def test_openai_body_keeps_only_standard_arguments():
    body = openai_body(spec("https://x/v1"), {"model": "gpt", "messages": [], "stream": True, "min_p": 0.1,
                                              "tools": [], "max_tokens": 9, "prompt_cache_key": "kite-agent"})
    assert body == {"model": "gpt-up", "messages": [], "tools": [], "max_tokens": 9, "stream": False,
                    "prompt_cache_key": "kite-agent"}


def test_a_contributor_model_needs_the_owners_consent_and_muse_refuses_no_reasoning(tmp_path):
    raw = raw_config(tmp_path)
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 40 + "\n")
    meta = {"base_url": "https://api.meta.ai/v1", "upstream": {"gpt": "muse-spark-1.3-contributor"}}
    raw["providers"].append(relay_provider(tmp_path, **meta))
    with pytest.raises(ConfigError, match="contributor model"):
        validate_config(raw)
    raw["providers"][-1] = relay_provider(tmp_path, **meta, allow_training_on_my_data="yes")
    with pytest.raises(ConfigError, match="true or false"):
        validate_config(raw)
    raw["providers"][-1] = relay_provider(tmp_path, **meta, allow_training_on_my_data=True)
    validate_config(raw)
    raw["providers"][-1] = relay_provider(tmp_path, base_url="https://api.meta.ai/v1",
                                          upstream={"gpt": "muse-spark-1.3"})
    raw.setdefault("gateway", {})["aliases"] = {"gpt-quick": {"model": "gpt", "params": {"reasoning_effort": "low",
                                                                                         "prompt_cache_key": "kite"}}}
    validate_config(raw)
    raw["gateway"]["aliases"]["gpt-quick"]["params"]["reasoning_effort"] = "none"
    with pytest.raises(ConfigError, match="refuse reasoning_effort none"):
        validate_config(raw)
    raw["providers"][-1] = relay_provider(tmp_path)                     # OpenRouter: "none" is its business
    validate_config(raw)


def test_worker_add_api_and_spend_commands(tmp_path, monkeypatch, capsys):
    from poc.kaggle_worker import cli

    raw = raw_config(tmp_path)
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 40 + "\n")
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw))
    asked = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": asked.append(prompt) or "sk-or-new")
    assert cli.main(["--config", str(path), "worker", "add-api", "openrouter", "--kind", "openai",
                     "--base-url", "https://openrouter.ai/api/v1", "--model", "gpt=openai/gpt-5-mini",
                     "--model", "claude", "--price-in", "0.25", "--price-out", "2", "--price-cached", "0.025",
                     "--daily-cap", "1"]) == 0
    report = json.loads(capsys.readouterr().out)
    key = tmp_path / "secrets" / "api_key_openrouter"
    assert key.read_text() == "sk-or-new\n" and key.stat().st_mode & 0o777 == 0o600 and len(asked) == 1
    assert "sk-or-new" not in json.dumps(report) and "warning" not in report
    saved = json.loads(path.read_text())["providers"][-1]
    assert saved["relay"] == {"kind": "openai", "price": {"input": 0.25, "output": 2.0, "cached": 0.025},
                              "base_url": "https://openrouter.ai/api/v1", "upstream": {"gpt": "openai/gpt-5-mini"},
                              "caps": {"daily_usd": 1.0}}
    assert (saved["model"], saved["models"], saved["quota"]["concurrency"]) == ("gpt", ["claude"], 2)
    assert cli.main(["--config", str(path), "worker", "add-api", "meta", "--kind", "openai", "--base-url",
                     "https://api.meta.ai/v1", "--model", "muse=muse-spark-1.3", "--max-tokens", "65536",
                     "--stream", "--context", "262144", "--daily-cap", "2"]) == 0
    capsys.readouterr()
    saved = json.loads(path.read_text())
    assert (saved["providers"][-1]["relay"]["max_tokens"], saved["providers"][-1]["relay"]["stream"]) == (65536, True)
    assert saved["gateway"]["model_context"]["muse"] == 262144
    assert cli.main(["--config", str(path), "worker", "add-api", "openrouter", "--kind", "openai",
                     "--base-url", "https://x.ai/v1", "--model", "a"]) != 0
    assert "already exists" in capsys.readouterr().err
    Journal(tmp_path / "journal").write("spend", {"ts": __import__("time").time(), "worker": "openrouter",
                                                  "usd": 0.4})
    assert cli.main(["--config", str(path), "worker", "spend"]) == 0
    [row] = [r for r in json.loads(capsys.readouterr().out)["workers"] if r["worker"] == "openrouter"]
    assert (row["worker"], row["today_usd"], row["daily_cap"]) == ("openrouter", 0.4, 1.0)


def test_doctor_shows_api_workers_and_warns_near_the_cap(tmp_path):
    import time as clock

    from poc.kaggle_worker.doctor import run_checks
    from tests.poc.kaggle_worker.test_doctor import probes

    raw = raw_config(tmp_path)
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 40 + "\n")
    raw["providers"].append(relay_provider(tmp_path))
    config = validate_config(raw)
    Journal(tmp_path / "journal").write("spend", {"ts": clock.time(), "worker": "openrouter", "usd": 0.85})
    checks = {c.name: c for c in run_checks(config, tmp_path / "config.yaml", probes()[0])}
    check = checks["worker API openrouter"]
    assert check.status == "warn" and "0.85/1.00 USD hôm nay" in check.fix



# ------------------------------------------------------------------ reservations & the durable store
def test_reservations_hold_money_against_the_cap_until_they_settle_or_release():
    capped = spec("https://provider.example", daily_cap=1.0, monthly_cap=10.0)
    ledger = SpendLedger(clock=lambda: DAY)
    first = ledger.reserve(capped, 0.4, DAY)
    second = ledger.reserve(capped, 0.4, DAY)
    assert first and second
    assert ledger.reserve(capped, 0.4, DAY) is None            # 0.4 + 0.4 + 0.4 would pass the cap
    assert ledger.reserved("api", DAY) == pytest.approx((0.8, 0.8))
    ledger.settle(first, 0.3, DAY)                             # really spent less than the hold
    assert ledger.spent("api", DAY) == pytest.approx((0.3, 0.3))
    assert ledger.reserve(capped, 0.4, DAY) is None            # 0.3 settled + 0.4 held + 0.4 new > cap
    ledger.release(second)
    assert ledger.reserved("api", DAY) == (0.0, 0.0)
    assert ledger.reserve(capped, 0.4, DAY) is not None        # room again once the hold is gone
    assert ledger.reserved("api", DAY) == pytest.approx((0.4, 0.4))
    ledger.settle("no-such-reservation", 5.0, DAY)             # unknown holds change nothing
    assert ledger.spent("api", DAY) == pytest.approx((0.3, 0.3))


def test_the_estimate_is_clamped_to_the_configured_ceiling():
    worker = spec("https://provider.example", max_tokens=1000)
    body = {"model": "gpt", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 999999}
    # 1000 completion tokens at the output price (clamped from 999999), plus the prompt estimate.
    prompt_chars = len(json.dumps(body["messages"], ensure_ascii=False)) \
        + len(json.dumps(body.get("tools") or [], ensure_ascii=False))
    prompt_tokens = prompt_chars // 4 + 1
    assert worker.estimate(body) == pytest.approx((prompt_tokens * 2.0 + 1000 * 8.0) / 1_000_000)
    no_limit = {"model": "gpt", "messages": [{"role": "user", "content": "hi"}]}
    assert worker.estimate(no_limit) == worker.estimate(body)  # no max_tokens: estimated at the ceiling


def test_two_requests_in_flight_cannot_pass_the_cap_together():
    async def scenario():
        seen = []
        upstream = TestServer(fake_provider([(200, openai_answer())] * 2, seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("api", TOKEN, ("gpt",))])
        # One answer's estimate (8192 output tokens at $8/M) is ~0.066: a 0.10 cap fits exactly one.
        relay = RelayWorker(spec(str(upstream.make_url("/v1")), daily_cap=0.10, slots=2),
                            gateway, SpendLedger(clock=lambda: DAY), clock=lambda: DAY)
        task = asyncio.create_task(relay.run(beat_every=0.05))
        jobs = [await gateway.submit({"model": "gpt", "messages": [{"role": "user", "content": "hi"}]},
                                     tag="chat") for _ in range(2)]
        outcomes = []
        for job in jobs:
            try:
                outcomes.append(("ok", await asyncio.wait_for(job.future, 5)))
            except Exception as exc:                            # GatewayError: the refused request
                outcomes.append(("error", str(exc)))
        task.cancel()
        await upstream.close()
        return outcomes, len(seen), relay.ledger.spent("api", DAY)

    outcomes, calls, spent = asyncio.run(scenario())
    assert sorted(kind for kind, _ in outcomes) == ["error", "ok"]
    assert "spend cap" in next(text for kind, text in outcomes if kind == "error")
    assert calls == 1                                          # the refused request never reached the provider
    assert spent[0] == pytest.approx(0.006) and spent[0] <= 0.10


def test_an_answer_without_usage_settles_at_the_estimate_never_at_zero():
    async def scenario():
        seen, records = [], []
        answer = openai_answer()
        del answer["usage"]                                    # this provider never reports usage
        upstream = TestServer(fake_provider([(200, answer)], seen))
        await upstream.start_server()
        gateway = ModelGateway([WorkerAuth("api", TOKEN, ("gpt",))])
        relay = RelayWorker(spec(str(upstream.make_url("/v1"))), gateway, SpendLedger(clock=lambda: DAY),
                            journal=lambda name, record: records.append((name, record)), clock=lambda: DAY)
        task = asyncio.create_task(relay.run(beat_every=0.05))
        job = await gateway.submit({"model": "gpt", "messages": [{"role": "user", "content": "hi"}],
                                    "max_tokens": 1000}, tag="chat")
        await asyncio.wait_for(job.future, 5)
        task.cancel()
        await upstream.close()
        return relay.ledger.spent("api", DAY), records, relay.spec.estimate(job.body)

    spent, records, estimate = asyncio.run(scenario())
    assert estimate > 0 and spent[0] == pytest.approx(estimate)
    spend = [r for name, r in records if name == "spend"]
    assert spend[0]["usd"] == pytest.approx(estimate) and spend[0]["estimated"] is True


def test_the_ledger_survives_journal_loss_and_imports_the_journal_once(tmp_path):
    store = SpendStore(tmp_path / "spend.sqlite3")
    journal_records = [{"worker": "api", "usd": 0.4, "ts": DAY}]
    ledger = SpendLedger(journal_records, clock=lambda: DAY, store=store)
    assert ledger.spent("api", DAY) == pytest.approx((0.4, 0.4))     # old journal money not forgotten
    ledger.add("api", 0.1, DAY)
    # The journal is gone now; a fresh ledger over the same store must see the same totals.
    fresh = SpendLedger(clock=lambda: DAY, store=store)
    assert fresh.spent("api", DAY) == pytest.approx((0.5, 0.5))
    again = SpendLedger(journal_records, clock=lambda: DAY, store=store)
    assert again.spent("api", DAY) == pytest.approx((0.5, 0.5))       # import ran once, not per start
