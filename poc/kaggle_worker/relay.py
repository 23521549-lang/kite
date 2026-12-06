"""Relay workers: Kite's own workers for providers it calls (paid APIs, servers it reaches by URL).

A relay worker lives in the gateway process and takes jobs from the same queue as the Kaggle pull
workers (heartbeat, next_job, complete). Choosing a worker, the journal, the stickiness of a task to
its worker and the retries therefore work the same for every provider. Each job goes to the provider:

- ``openai``: any OpenAI-compatible ``/chat/completions`` (OpenAI, OpenRouter, Groq, DeepSeek,
  Gemini's compatible endpoint, vLLM, Ollama, llama-server...);
- ``anthropic``: Anthropic's Messages API, translated to and from the OpenAI chat format.

With ``stream`` (always for a rented machine, pods.py; by default for Anthropic), the answer is read as
it is generated (SSE) and its chunks go straight to a streaming client, like a Kaggle worker's; RunPod's
proxy closes a request that has sent nothing for 100 seconds, and a long Claude answer (thinking counts
as output) would otherwise run into the HTTP timeout.

The token usage of every answer is priced into the spend ledger. Before a paid request runs, its
estimated maximum cost is reserved against the daily/monthly caps; afterwards the hold settles
at the real cost — or at the full estimate when the provider reports no usage, never at zero.
Settled amounts live in a small SQLite store (spend_ledger.py), so the caps survive journal
loss; the journal still gets its human-readable ``spend`` lines. A worker that reaches its cap
stops taking jobs, so the queue goes to the other workers, and the owner is told once (ntfy).
Keys never reach a log, the journal or a prompt.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import math
import secrets as token_secrets
import time
from typing import Any, Callable

KINDS = ("openai", "anthropic")
# 2026-10-21 rejects temperature, top_p and top_k on every model (docs: API versions).
ANTHROPIC_VERSION = "2026-10-21"
# Thinking blocks sent back after the conversation's prefix changed (OpenCode compacts it) are dropped
# instead of failing the request with a 400 (docs: preserved thinking, block_binding).
THINKING_BETA = "thinking-binding-controls-2026-08-01"
# reasoning_effort (OpenAI) -> output_config.effort (Anthropic); other values are dropped.
EFFORTS = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
# Parameters an OpenAI-style API accepts; llama-server extras (top_k, min_p, chat_template_kwargs,
# cache_prompt...) from Kite's aliases are dropped: OpenAI answers 400 to arguments it does not know.
OPENAI_PARAMS = ("model", "messages", "tools", "tool_choice", "temperature", "top_p", "max_tokens",
                 "max_completion_tokens", "stop", "response_format", "seed", "n", "presence_penalty",
                 "frequency_penalty", "parallel_tool_calls", "user", "logprobs", "top_logprobs",
                 "reasoning_effort", "prompt_cache_key")
RETRYABLE = (408, 409, 425, 429, 500, 502, 503, 504, 529)
# A provider that asks for a longer wait (Retry-After) is not tried again: the request fails at once and
# the client's next one goes on, instead of holding a slot that long. shortcut: 60 s is Kite's choice.
MAX_RETRY_AFTER = 60.0
# Anthropic's answers when money, not load, is the limit: retrying cannot succeed (docs: rate limits).
SPEND_LIMIT_MESSAGES = ("You have reached your specified API usage limits",
                        "You have reached your specified workspace API usage limits")


class RelayError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False, retry_after: float | None = None,
                 spend_limit: str | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after          # seconds the provider asked to wait (Retry-After)
        self.spend_limit = spend_limit          # the provider's message when its spend limit is reached


def _header_secrets(headers: dict) -> list[str]:
    """The credential values a call presented (Bearer token, x-api-key)."""
    secrets: list[str] = []
    authorization = str(headers.get("Authorization") or "")
    if authorization.startswith("Bearer ") and authorization[7:].strip():
        secrets.append(authorization[7:].strip())
    api_key = str(headers.get("x-api-key") or "").strip()
    if api_key:
        secrets.append(api_key)
    return secrets


def http_error(status: int, text: str, headers, redact=()) -> RelayError:
    """The provider's refusal: may it be retried, after how long, and is it out of money.

    ``redact`` carries the credential values the call presented: the
    provider's body is untrusted text and must not echo the key back into
    the error (it lands in the journal and the task's error answer)."""
    for secret in redact or ():
        if secret:
            text = text.replace(str(secret), "***")
    try:
        error = json.loads(text).get("error")
    except (json.JSONDecodeError, AttributeError):
        error = None
    error = error if isinstance(error, dict) else {}
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    message = str(error.get("message") or "")
    spent = ((status == 429 and details.get("error_code") == "enforced_spend_limit_reached")
             or (status == 400 and message.startswith(SPEND_LIMIT_MESSAGES)))
    try:
        wait = float(headers.get("retry-after"))
    except (TypeError, ValueError):
        wait = None
    # The provider's own message, cut short, with the presented key redacted.
    return RelayError(f"HTTP {status}: {text[:300]}", retryable=status in RETRYABLE and not spent,
                      retry_after=wait, spend_limit=message[:200] if spent else None)


class RelayCancelled(Exception):
    """The client no longer wants the answer (it went away, the task was cancelled)."""


ChunkSink = Callable[[dict], bool]          # a streamed chunk -> False when nobody wants the rest


@dataclass(frozen=True)
class RelaySpec:
    worker_id: str
    kind: str                           # openai | anthropic
    base_url: str
    api_key: str | None
    models: tuple[str, ...]             # Kite's names for the models this worker serves
    upstream: dict[str, str] = field(default_factory=dict)   # Kite name -> the provider's model name
    slots: int = 1
    price_in: float = 0.0               # USD per million prompt tokens
    price_out: float = 0.0              # USD per million completion tokens
    price_cached: float | None = None   # per million prompt tokens read from the cache; None: price_in
    price_cache_write: float | None = None   # per million written to it (Anthropic); None: see below
    cache_ttl: str = "5m"               # Anthropic prompt cache lifetime: 5m or 1h (writes cost 1.25x or 2x)
    keep_thinking: bool = False         # Anthropic: send Claude's thinking blocks back (ThinkingMemory)
    speed: str = "standard"             # Anthropic: "fast" = fast mode (Opus 5.5, Fable 5.2; its own prices)
    protocol: str = "chat"              # openai: chat (Chat Completions) or responses (Responses API)
    daily_cap: float | None = None      # USD
    monthly_cap: float | None = None    # USD
    timeout: float = 600.0
    stream: bool = False                # read the answer as SSE
    pod: Any = None                     # config.PodConfig of a rented machine Kite starts and stops
    max_tokens: int = 8192              # ceiling for one answer, clamps the spend reservation estimate

    @property
    def paid(self) -> bool:
        return self.price_in > 0 or self.price_out > 0 or self.pod is not None

    def upstream_model(self, model: str) -> str:
        return self.upstream.get(model, model)

    @property
    def cached_price(self) -> float:
        return self.price_in if self.price_cached is None else self.price_cached

    @property
    def cache_write_price(self) -> float:
        """Unset: Anthropic's price for a cache write, 1.25x input (2x for an hour). Only Anthropic bills writes."""
        if self.price_cache_write is not None:
            return self.price_cache_write
        if self.kind != "anthropic":
            return self.price_in
        return self.price_in * (2.0 if self.cache_ttl == "1h" else 1.25)

    def cost(self, usage: dict[str, Any] | None) -> float:
        """Prompt tokens are priced by where they came from: read from the cache, written to it, or neither.
        shortcut: one price per worker; Haiku 5.5 prompts over 100k tokens cost 5x, so a worker whose
        prompts often pass that is configured with the higher tier's prices."""
        usage = usage if isinstance(usage, dict) else {}
        prompt = _token_count(usage.get("prompt_tokens")) or 0
        completion = _token_count(usage.get("completion_tokens")) or 0
        cached, written = cache_tokens(usage)
        fresh = max(prompt - cached - written, 0)
        return (fresh * self.price_in + cached * self.cached_price + written * self.cache_write_price
                + completion * self.price_out) / 1_000_000

    def estimate(self, body: dict[str, Any]) -> float:
        """The most this request can cost: the reservation held against the caps before it runs.

        The answer is bounded by the request's ``max_tokens`` clamped to this worker's ceiling
        (a request without one is estimated at the ceiling). Prompt tokens are not known before
        the call, so they are estimated from the messages' size (about 4 characters per token,
        the usual rough ratio) — deliberately generous, because settling releases the difference.
        """
        wanted = body.get("max_tokens") or body.get("max_completion_tokens")
        if not isinstance(wanted, int) or isinstance(wanted, bool) or wanted <= 0:
            wanted = self.max_tokens
        completion = min(wanted, self.max_tokens)
        # ``n`` answers are billed n times (OpenAI-compatible providers); a malformed n counts as one.
        copies = body.get("n")
        copies = min(copies, 10000) if isinstance(copies, int) and not isinstance(copies, bool) and copies > 1 else 1
        try:
            prompt_chars = len(json.dumps(body.get("messages") or [], ensure_ascii=False)) \
                + len(json.dumps(body.get("tools") or [], ensure_ascii=False))
        except (TypeError, ValueError):
            prompt_chars = 0
        prompt = prompt_chars // 4 + 1
        # The whole prompt may be written to the cache, which costs more than reading it plainly.
        return (prompt * max(self.price_in, self.cache_write_price)
                + copies * completion * self.price_out) / 1_000_000


def _token_count(value: Any) -> int | None:
    """A usage token count as a non-negative int, or None when the provider's value is not one
    (missing, a string, a bool, negative, NaN/infinite): such a usage cannot be trusted."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    count = int(value)
    return count if count >= 0 else None


def cache_tokens(usage: dict[str, Any]) -> tuple[int, int]:
    """(read from the cache, written to it) prompt tokens of an OpenAI-format usage: OpenAI's
    ``prompt_tokens_details.cached_tokens``; the write count is Anthropic's, kept by anthropic_to_openai."""
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    return _token_count(cached) or 0, _token_count(usage.get("cache_creation_input_tokens")) or 0


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _month(ts: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(ts))


# A reservation older than this is forgotten: a request runs at most two attempts at the
# largest provider timeout (3600s each) plus the retry wait (<=60s), so a hold older than
# that with margin belongs to a serve loop that died.
RESERVATION_MAX_AGE = 7800.0


class SpendLedger:
    """USD spent per worker, per UTC day and month, plus the money held by in-flight requests.

    With a ``store`` (spend_ledger.SpendStore) the settled amounts are durable: the totals are
    loaded from the SQLite database and every ``add`` is written through, so deleting the
    journal no longer resets the caps. ``records`` are then the journal's old ``spend`` lines,
    imported into the store exactly once. Without a store the ledger is memory-only, as before.

    Caps are enforced twice: ``over_cap`` on settled money (the heartbeat gate) and ``reserve``
    before a paid request runs — the reservation holds the request's estimated maximum cost, so
    requests in flight cannot together overspend the cap by more than their own estimates.
    Reservations live in memory only: a gateway restart releases them, which is correct because
    the requests they held died with the process.
    """

    def __init__(self, records: list[dict] = (), *, clock: Callable[[], float] = time.time,
                 store=None) -> None:
        self.clock = clock
        self.store = store
        self.day: dict[tuple[str, str], float] = {}
        self.months: dict[tuple[str, str], float] = {}
        if store is not None:
            store.import_journal_once(list(records))
            records = store.records()
        for record in records:
            worker, usd, ts = record.get("worker"), record.get("usd"), record.get("ts")
            if (isinstance(worker, str) and isinstance(usd, (int, float))
                    and not isinstance(usd, bool) and isinstance(ts, (int, float))):
                self._count(worker, float(usd), float(ts))
        self._reservations: dict[str, tuple[str, float, float]] = {}   # id -> (worker, usd, ts)
        self._reservation_seq = 0

    def _count(self, worker: str, usd: float, ts: float) -> None:
        usd = float(usd)
        if not math.isfinite(usd):
            usd = 0.0                       # NaN/inf is not money: counting it would poison every cap check
        usd = max(usd, 0.0)                 # spend never runs backwards: a negative amount is not a credit
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
            return                          # no usable timestamp: the record cannot be bucketed
        try:
            day, month = _day(ts), _month(ts)
        except (OverflowError, ValueError, OSError):
            return                          # a ts gmtime cannot represent (corrupt journal line)
        self.day[(worker, day)] = self.day.get((worker, day), 0.0) + usd
        self.months[(worker, month)] = self.months.get((worker, month), 0.0) + usd

    def add(self, worker: str, usd: float, ts: float | None = None) -> None:
        ts = self.clock() if ts is None else ts
        usd = float(usd)
        usd = max(usd, 0.0) if math.isfinite(usd) else 0.0
        self._count(worker, usd, ts)
        if self.store is not None:
            self.store.add(worker, usd, ts)

    def spent(self, worker: str, now: float | None = None) -> tuple[float, float]:
        now = self.clock() if now is None else now
        return self.day.get((worker, _day(now)), 0.0), self.months.get((worker, _month(now)), 0.0)

    def over_cap(self, spec: RelaySpec, now: float | None = None) -> str | None:
        """Why this worker may not take more jobs now, or None."""
        day, month = self.spent(spec.worker_id, now)
        for cap in (spec.daily_cap, spec.monthly_cap):
            if cap is not None and not math.isfinite(cap):
                return "trần chi phí không hợp lệ (không phải số hữu hạn)"   # a NaN cap fails closed
        if spec.daily_cap is not None and day >= spec.daily_cap:
            return f"đã chi {day:.2f}/{spec.daily_cap:.2f} USD hôm nay (làm mới 00:00 UTC)"
        if spec.monthly_cap is not None and month >= spec.monthly_cap:
            return f"đã chi {month:.2f}/{spec.monthly_cap:.2f} USD tháng này (làm mới ngày 1, UTC)"
        return None

    # ------------------------------------------------------------------ reservations
    def reserved(self, worker: str, now: float | None = None) -> tuple[float, float]:
        """(day, month) USD currently held by this worker's in-flight requests."""
        now = self.clock() if now is None else now
        day = month = 0.0
        for held_worker, usd, ts in list(self._reservations.values()):
            if now - ts > RESERVATION_MAX_AGE:
                continue
            if held_worker != worker:
                continue
            if _day(ts) == _day(now):
                day += usd
            if _month(ts) == _month(now):
                month += usd
        return day, month

    def reserve(self, spec: RelaySpec, estimate: float, now: float | None = None) -> str | None:
        """Hold ``estimate`` USD against ``spec``'s caps; a reservation id, or None if the hold
        itself would pass a cap (settled + held + estimate). Synchronous on purpose: the check
        and the hold are one step, so two serve loops of the same worker cannot both pass."""
        now = self.clock() if now is None else now
        estimate = float(estimate)
        if not math.isfinite(estimate):
            return None                     # an unpriceable request fails closed, before the provider call
        for cap in (spec.daily_cap, spec.monthly_cap):
            if cap is not None and not math.isfinite(cap):
                return None                 # NaN comparisons are all False: a NaN cap would never bind
        estimate = max(estimate, 0.0)
        stale = [rid for rid, (_w, _u, ts) in self._reservations.items() if now - ts > RESERVATION_MAX_AGE]
        for rid in stale:
            del self._reservations[rid]
        day, month = self.spent(spec.worker_id, now)
        held_day, held_month = self.reserved(spec.worker_id, now)
        if spec.daily_cap is not None and day + held_day + estimate > spec.daily_cap:
            return None
        if spec.monthly_cap is not None and month + held_month + estimate > spec.monthly_cap:
            return None
        self._reservation_seq += 1
        rid = f"r{self._reservation_seq}"
        self._reservations[rid] = (spec.worker_id, float(estimate), now)
        return rid

    def settle(self, reservation: str | None, actual: float, ts: float | None = None) -> None:
        """Release a hold and count what was really spent (durable, through the store)."""
        held = self._reservations.pop(reservation, None) if reservation else None
        if held is None:
            return
        self.add(held[0], actual, ts)

    def release(self, reservation: str | None) -> None:
        """Drop a hold without counting anything (the provider was never charged)."""
        if reservation:
            self._reservations.pop(reservation, None)


# ---------------------------------------------------------------- OpenAI-compatible
def openai_body(spec: RelaySpec, body: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in body.items() if k in OPENAI_PARAMS}
    out["model"] = spec.upstream_model(str(body.get("model", "")))
    out["stream"] = False
    for key in ("max_tokens", "max_completion_tokens"):
        if isinstance(out.get(key), int) and not isinstance(out[key], bool) and out[key] > spec.max_tokens:
            out[key] = spec.max_tokens          # the ceiling the spend reservation was sized with
    return out


async def openai_call(spec: RelaySpec, body: dict[str, Any], session, sink: ChunkSink | None = None) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if spec.api_key:
        headers["Authorization"] = f"Bearer {spec.api_key}"
    if spec.stream:
        return await _stream(session, spec.base_url.rstrip("/") + "/chat/completions",
                             {**openai_body(spec, body), "stream": True, "stream_options": {"include_usage": True}},
                             headers, spec.timeout, sink)
    data = await _post(session, spec.base_url.rstrip("/") + "/chat/completions", openai_body(spec, body),
                       headers, spec.timeout)
    if not isinstance(data.get("choices"), list) or not data["choices"]:
        raise RelayError("the provider's answer has no choices")
    return data


# ---------------------------------------------------------------- Anthropic
def _turn_key(tool_ids: list[str], text: str) -> str | None:
    """One assistant turn: its tool calls' ids, or for a turn without tool calls a hash of its text."""
    if tool_ids:
        return "tools:" + ",".join(sorted(tool_ids))
    return "text:" + hashlib.sha256(text.encode()).hexdigest() if text else None


class ThinkingMemory:
    """Assistant turns as the API sent them: Claude's with their thinking blocks and signatures, or the
    Responses API's with their encrypted reasoning items (``keep``; same rules below).

    In a tool loop the thinking blocks must go back unchanged with the tool calls they came with, and on
    Claude 5.5 every earlier turn's thinking stays in context (docs: thinking); the OpenAI format the
    client keeps the conversation in has no place for them. So each turn with thinking is kept here,
    found again by its tool calls' ids (or its text), and sent as it was. In memory only: never in a
    log, the journal or a prompt. A gateway restart empties it; turns are then rebuilt from the
    client's copy as before, and the API drops the thinking it can no longer match (THINKING_BETA).
    A turn found again stays (its hour starts again), so a long task keeps its whole history.
    shortcut: an hour and 2000 turns per worker are Kite's guesses; measure before changing them.
    """

    def __init__(self, *, ttl: float = 3600.0, size: int = 2000, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl, self.size, self.clock = ttl, size, clock
        self._turns: OrderedDict[str, tuple[list[dict], float]] = OrderedDict()

    def remember(self, content: list[dict]) -> None:
        if not any(block.get("type") in ("thinking", "redacted_thinking") for block in content):
            return                                  # rebuilding it loses nothing
        self.keep([b.get("id", "") for b in content if b.get("type") == "tool_use"],
                  "".join(b.get("text", "") for b in content if b.get("type") == "text"), content)

    def keep(self, tool_ids: list[str], text: str, content: list[dict]) -> None:
        """Keep ``content`` for the assistant turn with these tool call ids (or, without, this text)."""
        key = _turn_key(tool_ids, text)
        if key is None:
            return
        now = self.clock()
        self._turns[key] = (content, now)
        self._turns.move_to_end(key)
        # Oldest use first: drop past the size, and the turns nobody used for an hour.
        while len(self._turns) > self.size or now - next(iter(self._turns.values()))[1] > self.ttl:
            self._turns.popitem(last=False)

    def recall(self, message: dict) -> list[dict] | None:
        """The turn Claude sent for this OpenAI assistant message, or None to rebuild it."""
        key = _turn_key([str(call.get("id") or "") for call in message.get("tool_calls") or []],
                        _text(message.get("content")))
        found = self._turns.get(key) if key else None
        if found is None or self.clock() - found[1] > self.ttl:
            return None
        self._turns[key] = (found[0], self.clock())
        self._turns.move_to_end(key)
        return list(found[0])


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type") in ("text", "input_text"))
    return "" if content is None else str(content)


def _image_block(part: dict) -> dict | None:
    url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) \
        else part.get("image_url")
    if not isinstance(url, str):
        return None
    if url.startswith("data:") and ";base64," in url:
        media, data = url[5:].split(";base64,", 1)
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
    if url.startswith("https://"):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


def anthropic_body(spec: RelaySpec, body: dict[str, Any], memory: ThinkingMemory | None = None) -> dict[str, Any]:
    """An OpenAI chat request as an Anthropic Messages request; assistant turns ``memory`` still has are
    sent as Claude sent them."""
    system: list[str] = []
    messages: list[dict] = []

    def add(role: str, blocks: list[dict]) -> None:
        blocks = [b for b in blocks if not (b.get("type") == "text" and not b.get("text"))]
        if not blocks:
            return
        if messages and messages[-1]["role"] == role:        # Anthropic wants turns to alternate
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})

    for message in body.get("messages") or []:
        role, content = message.get("role"), message.get("content")
        if role in ("system", "developer"):
            system.append(_text(content))
        elif role == "user":
            blocks = []
            for part in content if isinstance(content, list) else [{"type": "text", "text": _text(content)}]:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    image = _image_block(part)
                    if image:
                        blocks.append(image)
                elif isinstance(part, dict):
                    blocks.append({"type": "text", "text": part.get("text", "")})
            add("user", blocks)
        elif role == "assistant" and memory is not None and (kept := memory.recall(message)) is not None:
            add("assistant", kept)
        elif role == "assistant":
            blocks = [{"type": "text", "text": _text(content)}]
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except json.JSONDecodeError:
                    arguments = {"_raw": function.get("arguments")}
                blocks.append({"type": "tool_use", "id": call.get("id") or f"call_{len(blocks)}",
                               "name": function.get("name", ""),
                               "input": arguments if isinstance(arguments, dict) else {"value": arguments}})
            add("assistant", blocks)
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": message.get("tool_call_id", ""),
                          "content": _text(content)}])
    out: dict[str, Any] = {
        "model": spec.upstream_model(str(body.get("model", ""))),
        "messages": messages,
        "max_tokens": min(int(body.get("max_tokens") or body.get("max_completion_tokens") or 8192),
                          spec.max_tokens),
        # Automatic prompt caching: the API puts the breakpoint on the last block it can cache, so an agent's
        # next turn reads the conversation so far at a tenth of the input price or less (docs: prompt caching).
        "cache_control": {"type": "ephemeral", **({"ttl": "1h"} if spec.cache_ttl == "1h" else {})},
    }
    if spec.speed == "fast":
        # Faster output, not a faster first token; its own rate limit (a 429 is not retried at standard speed)
        # and its own cache. shortcut: Opus 5 and 4.8 also need the beta header fast-mode-2026-02-01 (unsent).
        out["speed"] = "fast"
    if spec.keep_thinking:
        # Adaptive is the default on Claude 5.5 and Fable 5.2, and block_binding needs it on Sonnet and Haiku.
        out["thinking"] = {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    if any(system):
        out["system"] = "\n\n".join(s for s in system if s)
    effort = EFFORTS.get(str(body.get("reasoning_effort") or ""))
    if effort:
        out["output_config"] = {"effort": effort}
    stop = body.get("stop")
    if stop:
        out["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    choice = body.get("tool_choice")
    tools = body.get("tools") or []
    if tools and choice != "none":
        out["tools"] = [{"name": (t.get("function") or {}).get("name", ""),
                         "description": (t.get("function") or {}).get("description", ""),
                         "input_schema": (t.get("function") or {}).get("parameters")
                         or {"type": "object", "properties": {}}}
                        for t in tools if isinstance(t, dict)]
        # A forced tool is left out (= auto): Opus 5.5, Sonnet 5.5 and Fable 5.2 answer 400 to it.
        # shortcut: Haiku 5.5 accepts it but loses it too; keep it for Haiku if a caller ever needs it.
    return out


def forced_tool(body: dict[str, Any]) -> bool:
    choice = body.get("tool_choice")
    return choice == "required" or (isinstance(choice, dict) and bool((choice.get("function") or {}).get("name")))


STOP_REASONS = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls",
                "pause_turn": "stop", "refusal": "stop", "model_context_window_exceeded": "length"}


def anthropic_to_openai(data: dict[str, Any], model: str) -> dict[str, Any]:
    text, calls = [], []
    for block in data.get("content") or []:
        if block.get("type") == "text":
            text.append(block.get("text", ""))
        elif block.get("type") == "tool_use":
            calls.append({"id": block.get("id", ""), "type": "function",
                          "function": {"name": block.get("name", ""),
                                       "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False)}})
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None}
    if calls:
        message["tool_calls"] = calls
    usage = data.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    # Provider usage is untrusted text: counts go through _token_count like the
    # OpenAI path. A missing/malformed input or output count makes the whole
    # usage untrustworthy (prompt 0), so _serve settles at the full estimate;
    # malformed cache counts fall back to 0, which prices the prompt at the
    # full rate — the safe direction.
    read = _token_count(usage.get("cache_read_input_tokens")) or 0
    written = _token_count(usage.get("cache_creation_input_tokens")) or 0
    input_tokens = _token_count(usage.get("input_tokens"))
    output_tokens = _token_count(usage.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        prompt = completion = 0
    else:
        prompt = input_tokens + read + written
        completion = output_tokens
    return {"id": f"chatcmpl-{data.get('id', token_secrets.token_hex(8))}", "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": message,
                         "finish_reason": STOP_REASONS.get(data.get("stop_reason"), "stop")}],
            # OpenAI's shape, with the cache reads where OpenAI puts them and Anthropic's write count.
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                      "prompt_tokens_details": {"cached_tokens": read}, "cache_creation_input_tokens": written,
                      **({"speed": usage["speed"]} if usage.get("speed") else {})}}


async def anthropic_call(spec: RelaySpec, body: dict[str, Any], session, sink: ChunkSink | None = None,
                         memory: ThinkingMemory | None = None) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", "anthropic-version": ANTHROPIC_VERSION}
    if spec.api_key:
        headers["x-api-key"] = spec.api_key
    if spec.keep_thinking:
        headers["anthropic-beta"] = THINKING_BETA
    url, model = spec.base_url.rstrip("/") + "/v1/messages", str(body.get("model", ""))
    payload = anthropic_body(spec, body, memory)
    if spec.stream:
        data = await _anthropic_stream(session, url, {**payload, "stream": True}, headers, spec.timeout, sink, model)
    else:
        data = await _post(session, url, payload, headers, spec.timeout)
    if memory is not None:
        memory.remember(data.get("content") or [])
    return anthropic_to_openai(data, model)


async def _anthropic_stream(session, url: str, payload: dict, headers: dict, timeout: float,
                            sink: ChunkSink | None, model: str) -> dict:
    """The Messages stream (SSE, docs: streaming): text and tool-call pieces go to ``sink`` as OpenAI
    chunks as they come, and the message is put back together whole — thinking blocks and their
    signatures included — as the non-streamed API would have answered it."""
    import aiohttp

    message: dict[str, Any] = {"usage": {}}
    blocks: dict[int, dict] = {}            # content blocks by their index
    calls: dict[int, int] = {}              # tool_use block index -> OpenAI tool call index
    pieces: dict[int, list[str]] = {}       # tool_use block index -> its input JSON, in pieces
    sent = [False]

    def emit(delta: dict, finish: str | None = None, usage: dict | None = None) -> None:
        chunk: dict[str, Any] = {"id": f"chatcmpl-{message.get('id') or 'kite'}", "object": "chat.completion.chunk",
                                 "created": int(time.time()), "model": model,
                                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage:
            chunk["usage"] = usage
        sent[0] = True
        if sink is not None and not sink(chunk):
            raise RelayCancelled()

    try:
        async with session.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(
                total=timeout, sock_read=min(timeout, 300))) as response:
            if response.status >= 400:
                raise http_error(response.status, await response.text(), response.headers,
                                 redact=_header_secrets(headers))
            async for raw in response.content:
                line = raw.strip()
                if not line.startswith(b"data:"):
                    continue                    # "event:" names repeat the data's type; blank lines end events
                try:
                    event = json.loads(line[5:].strip())
                except json.JSONDecodeError as exc:
                    raise RelayError("the provider sent a stream that is not JSON") from exc
                kind = event.get("type") if isinstance(event, dict) else None
                index = event.get("index") if isinstance(event, dict) else None
                if kind == "message_start":
                    start = event.get("message") or {}
                    message["id"] = start.get("id")
                    message["usage"].update(start.get("usage") or {})
                    emit({"role": "assistant", "content": ""})
                elif kind == "content_block_start" and isinstance(index, int):
                    block = blocks[index] = dict(event.get("content_block") or {})
                    if block.get("type") == "tool_use":
                        calls[index], pieces[index] = len(calls), []
                        emit({"tool_calls": [{"index": calls[index], "id": block.get("id", ""), "type": "function",
                                              "function": {"name": block.get("name", ""), "arguments": ""}}]})
                elif kind == "content_block_delta" and index in blocks:
                    delta, block = event.get("delta") or {}, blocks[index]
                    if delta.get("type") == "text_delta":
                        block["text"] = block.get("text", "") + delta.get("text", "")
                        if delta.get("text"):
                            emit({"content": delta["text"]})
                    elif delta.get("type") == "input_json_delta" and index in pieces:
                        pieces[index].append(delta.get("partial_json", ""))
                        if delta.get("partial_json"):
                            emit({"tool_calls": [{"index": calls[index],
                                                  "function": {"arguments": delta["partial_json"]}}]})
                    elif delta.get("type") in ("thinking_delta", "signature_delta"):
                        key = "thinking" if delta["type"] == "thinking_delta" else "signature"
                        block[key] = block.get(key, "") + delta.get(key, "")
                elif kind == "content_block_stop" and index in pieces:
                    text = "".join(pieces[index])
                    try:
                        blocks[index]["input"] = json.loads(text) if text else {}
                    except json.JSONDecodeError:
                        blocks[index]["input"] = {"_raw": text}
                elif kind == "message_delta":
                    message["stop_reason"] = (event.get("delta") or {}).get("stop_reason") or message.get("stop_reason")
                    message["usage"].update(event.get("usage") or {})     # cumulative counts
                elif kind == "message_stop":
                    break
                elif kind == "error":
                    error = event.get("error") or {}
                    raise RelayError(f"the provider stopped: {str(error)[:300]}",
                                     retryable=error.get("type") in ("overloaded_error", "api_error") and not sent[0])
    except asyncio.TimeoutError as exc:
        raise RelayError(f"no answer within {timeout:.0f}s", retryable=not sent[0]) from exc
    except aiohttp.ClientError as exc:
        raise RelayError(f"cannot reach the provider ({type(exc).__name__})", retryable=not sent[0]) from exc
    if "id" not in message:
        raise RelayError("the provider's stream had no answer", retryable=True)
    if not message.get("stop_reason"):           # closed before message_delta: part of an answer, part billed
        raise RelayError("the provider's stream ended in the middle of the answer", retryable=not sent[0])
    data = {**message, "content": [blocks[i] for i in sorted(blocks)]}
    answer = anthropic_to_openai(data, model)
    emit({}, answer["choices"][0]["finish_reason"], answer["usage"])
    return data


async def _post(session, url: str, payload: dict, headers: dict, timeout: float) -> dict:
    import aiohttp

    try:
        async with session.post(url, json=payload, headers=headers,
                                timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            text = await response.text()
            if response.status >= 400:
                raise http_error(response.status, text, response.headers, redact=_header_secrets(headers))
            try:
                return json.loads(text)
            except json.JSONDecodeError as exc:
                raise RelayError("the provider did not answer with JSON") from exc
    except asyncio.TimeoutError as exc:
        raise RelayError(f"no answer within {timeout:.0f}s", retryable=True) from exc
    except aiohttp.ClientError as exc:
        raise RelayError(f"cannot reach the provider ({type(exc).__name__})", retryable=True) from exc


async def _stream(session, url: str, payload: dict, headers: dict, timeout: float,
                  sink: ChunkSink | None) -> dict:
    """POST with stream: true; pass each chunk to ``sink`` and return the whole answer."""
    import aiohttp

    from .pull_worker import assemble_stream

    chunks: list[dict] = []
    try:
        async with session.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(
                total=timeout, sock_read=min(timeout, 300))) as response:
            if response.status >= 400:
                raise http_error(response.status, await response.text(), response.headers,
                                 redact=_header_secrets(headers))
            async for raw in response.content:
                line = raw.strip()
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError as exc:
                    raise RelayError("the provider sent a stream that is not JSON") from exc
                if not isinstance(chunk, dict):
                    continue
                if "error" in chunk:
                    raise RelayError(f"the provider stopped: {str(chunk['error'])[:300]}")
                chunks.append(chunk)
                if sink is not None and chunk.get("choices") and not sink(chunk):
                    raise RelayCancelled()
    except asyncio.TimeoutError as exc:
        raise RelayError(f"no answer within {timeout:.0f}s", retryable=not chunks) from exc
    except aiohttp.ClientError as exc:
        raise RelayError(f"cannot reach the provider ({type(exc).__name__})", retryable=not chunks) from exc
    if not any(chunk.get("choices") for chunk in chunks):
        raise RelayError("the provider's stream had no answer", retryable=True)
    return assemble_stream(chunks)


# ---------------------------------------------------------------- Responses API (relay protocol: responses)
# On Chat Completions a model's reasoning does not reach the next turn for an outside key (Meta hides it), so
# each turn of an agent loop reasons again from scratch. The Responses API hands it back encrypted: Kite asks
# for it (stateless, store false), keeps each turn's output items in ThinkingMemory and sends them back with
# that turn (docs: dev.meta.ai protocols/responses, reasoning). Off unless a worker sets it; measure first.
RESPONSES_PARAMS = ("temperature", "top_p", "prompt_cache_key", "parallel_tool_calls")


def responses_body(spec: RelaySpec, body: dict[str, Any], memory: ThinkingMemory | None = None) -> dict[str, Any]:
    """An OpenAI chat request as a Responses request; assistant turns ``memory`` still has go back as the API
    sent them, reasoning included. shortcut: stop and response_format are dropped (no Kite caller sends them
    to an agent model; Meta ignores stop and takes text.format for structured output)."""
    items: list[dict] = []
    for message in body.get("messages") or []:
        role, content = message.get("role"), message.get("content")
        if role in ("system", "developer", "user"):
            parts = []
            for part in content if isinstance(content, list) else [{"type": "text", "text": _text(content)}]:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    image = part.get("image_url")
                    url = image.get("url") if isinstance(image, dict) else image
                    if isinstance(url, str):
                        parts.append({"type": "input_image", "image_url": url})
                elif isinstance(part, dict) and part.get("text"):
                    parts.append({"type": "input_text", "text": part["text"]})
            if parts:
                items.append({"role": role, "content": parts})
        elif role == "assistant" and memory is not None and (kept := memory.recall(message)) is not None:
            items.extend(kept)
        elif role == "assistant":
            if _text(content):
                items.append({"role": "assistant", "content": [{"type": "output_text", "text": _text(content)}]})
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                items.append({"type": "function_call", "call_id": call.get("id") or f"call_{len(items)}",
                              "name": function.get("name", ""), "arguments": function.get("arguments") or "{}"})
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": message.get("tool_call_id", ""),
                          "output": _text(content)})
    wanted = body.get("max_tokens") or body.get("max_completion_tokens")
    if not isinstance(wanted, int) or isinstance(wanted, bool) or wanted <= 0:
        wanted = spec.max_tokens
    out: dict[str, Any] = {"model": spec.upstream_model(str(body.get("model", ""))), "input": items,
                           "store": False, "include": ["reasoning.encrypted_content"],
                           # the ceiling the spend reservation was sized with; the API's minimum is 16
                           "max_output_tokens": max(16, min(wanted, spec.max_tokens))}
    out.update({k: body[k] for k in RESPONSES_PARAMS if k in body})
    if body.get("reasoning_effort"):
        out["reasoning"] = {"effort": body["reasoning_effort"]}
    tools = [t.get("function") or {} for t in body.get("tools") or [] if isinstance(t, dict)]
    if tools and body.get("tool_choice") != "none":
        # Only auto is accepted (a forced tool is a 400): left out, like Claude's.
        out["tools"] = [{"type": "function", "name": f.get("name", ""), "description": f.get("description", ""),
                         "parameters": f.get("parameters") or {"type": "object", "properties": {}}} for f in tools]
    return out


def responses_to_openai(data: dict[str, Any], model: str) -> dict[str, Any]:
    text, calls = [], []
    for item in data.get("output") or []:
        if item.get("type") == "message":
            text += [c.get("text", "") for c in item.get("content") or [] if c.get("type") == "output_text"]
        elif item.get("type") == "function_call":
            calls.append({"id": item.get("call_id", ""), "type": "function",
                          "function": {"name": item.get("name", ""), "arguments": item.get("arguments") or "{}"}})
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None}
    if calls:
        message["tool_calls"] = calls
    cut = data.get("status") == "incomplete" and (data.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
    usage = data.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    # Same untrusted-usage rule as anthropic_to_openai: malformed input/output
    # counts zero the usage so _serve settles at the estimate; malformed detail
    # blocks only lose the detail.
    input_tokens = _token_count(usage.get("input_tokens"))
    output_tokens = _token_count(usage.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        prompt = completion = 0
    else:
        prompt, completion = input_tokens, output_tokens
    in_details = usage.get("input_tokens_details")
    out_details = usage.get("output_tokens_details")
    cached = _token_count(in_details.get("cached_tokens")) if isinstance(in_details, dict) else None
    reasoning = _token_count(out_details.get("reasoning_tokens")) if isinstance(out_details, dict) else None
    return {"id": f"chatcmpl-{data.get('id') or token_secrets.token_hex(8)}", "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": message,
                         "finish_reason": "tool_calls" if calls else "length" if cut else "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                      "prompt_tokens_details": {"cached_tokens": cached or 0},
                      "completion_tokens_details": {"reasoning_tokens": reasoning or 0}}}


def remember_output(memory: ThinkingMemory, output: list[dict]) -> None:
    """A turn with encrypted reasoning, kept by its tool calls' ids or its text (rebuilding the rest loses
    nothing), as the input items the API documents: the reasoning whole, the rest with only its own fields."""
    if not any(item.get("type") == "reasoning" and item.get("encrypted_content") for item in output):
        return
    items, calls, text = [], [], []
    for item in output:
        if item.get("type") == "reasoning" and item.get("encrypted_content"):
            items.append({"type": "reasoning", **({"id": item["id"]} if item.get("id") else {}),
                          "summary": item.get("summary") or [], "encrypted_content": item["encrypted_content"]})
        elif item.get("type") == "function_call":
            calls.append(str(item.get("call_id") or ""))
            items.append({"type": "function_call", "call_id": item.get("call_id", ""), "name": item.get("name", ""),
                          "arguments": item.get("arguments") or "{}"})
        elif item.get("type") == "message":
            said = "".join(c.get("text", "") for c in item.get("content") or [] if c.get("type") == "output_text")
            text.append(said)
            items.append({"role": "assistant", "content": [{"type": "output_text", "text": said}]})
    memory.keep(calls, "".join(text), items)


async def responses_call(spec: RelaySpec, body: dict[str, Any], session, sink: ChunkSink | None = None,
                         memory: ThinkingMemory | None = None) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if spec.api_key:
        headers["Authorization"] = f"Bearer {spec.api_key}"
    url, model = spec.base_url.rstrip("/") + "/responses", str(body.get("model", ""))
    payload = responses_body(spec, body, memory)
    if spec.stream:
        data = await _responses_stream(session, url, {**payload, "stream": True}, headers, spec.timeout, sink, model)
    else:
        data = await _post(session, url, payload, headers, spec.timeout)
    if data.get("status") == "failed":
        raise RelayError(f"the provider failed: {str(data.get('error'))[:300]}", retryable=True)
    if memory is not None:
        remember_output(memory, data.get("output") or [])
    return responses_to_openai(data, model)


async def _responses_stream(session, url: str, payload: dict, headers: dict, timeout: float,
                            sink: ChunkSink | None, model: str) -> dict:
    """The Responses stream (SSE): text and tool-call pieces go to ``sink`` as OpenAI chunks as they come; the
    answer is the response of its last event, whole (reasoning items included)."""
    import aiohttp

    calls: dict[int, list] = {}             # output index -> [OpenAI tool call index, arguments sent?]
    spoken: set[int] = set()                # output indexes whose text was streamed
    sent, final = [False], None

    def emit(delta: dict, finish: str | None = None, usage: dict | None = None) -> None:
        chunk: dict[str, Any] = {"id": "chatcmpl-kite", "object": "chat.completion.chunk", "created": int(time.time()),
                                 "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage:
            chunk["usage"] = usage
        sent[0] = True
        if sink is not None and not sink(chunk):
            raise RelayCancelled()

    def announce(index: int, item: dict) -> None:
        calls[index] = [len(calls), False]
        emit({"tool_calls": [{"index": calls[index][0], "id": item.get("call_id", ""), "type": "function",
                              "function": {"name": item.get("name", ""), "arguments": ""}}]})

    try:
        async with session.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(
                total=timeout, sock_read=min(timeout, 300))) as response:
            if response.status >= 400:
                raise http_error(response.status, await response.text(), response.headers,
                                 redact=_header_secrets(headers))
            async for raw in response.content:
                line = raw.strip()
                if not line.startswith(b"data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except json.JSONDecodeError as exc:
                    raise RelayError("the provider sent a stream that is not JSON") from exc
                if not isinstance(event, dict):
                    continue
                kind, index, item = event.get("type"), event.get("output_index"), event.get("item") or {}
                if kind == "response.created":
                    emit({"role": "assistant", "content": ""})
                elif kind == "response.output_text.delta" and event.get("delta"):
                    spoken.add(index)
                    emit({"content": event["delta"]})
                elif kind == "response.output_item.added" and item.get("type") == "function_call":
                    announce(index, item)
                elif kind == "response.function_call_arguments.delta" and index in calls and event.get("delta"):
                    calls[index][1] = True
                    emit({"tool_calls": [{"index": calls[index][0], "function": {"arguments": event["delta"]}}]})
                elif kind == "response.output_item.done" and item.get("type") == "function_call":
                    if index not in calls:
                        announce(index, item)
                    if not calls[index][1] and item.get("arguments"):     # the arguments came whole
                        emit({"tool_calls": [{"index": calls[index][0], "function": {"arguments": item["arguments"]}}]})
                elif kind == "response.output_item.done" and item.get("type") == "message" and index not in spoken:
                    text = "".join(c.get("text", "") for c in item.get("content") or [] if c.get("type") == "output_text")
                    if text:
                        emit({"content": text})
                elif kind in ("response.completed", "response.incomplete"):
                    final = event.get("response") or {}
                    break
                elif kind in ("response.failed", "error"):
                    error = (event.get("response") or {}).get("error") or event.get("error") or event
                    code = error.get("code") if isinstance(error, dict) else None
                    raise RelayError(f"the provider stopped: {str(error)[:300]}",
                                     retryable=code == "server_error" and not sent[0])
    except asyncio.TimeoutError as exc:
        raise RelayError(f"no answer within {timeout:.0f}s", retryable=not sent[0]) from exc
    except aiohttp.ClientError as exc:
        raise RelayError(f"cannot reach the provider ({type(exc).__name__})", retryable=not sent[0]) from exc
    if final is None:                       # closed before its last event: part of an answer, part billed
        raise RelayError("the provider's stream ended in the middle of the answer", retryable=not sent[0])
    answer = responses_to_openai(final, model)
    emit({}, answer["choices"][0]["finish_reason"], answer["usage"])
    return final


CALLS = {"openai": openai_call, "anthropic": anthropic_call}


# ---------------------------------------------------------------- the worker
class RelayWorker:
    """Takes jobs for ``spec`` from the gateway, answers them through the provider, counts the cost."""

    def __init__(self, spec: RelaySpec, gateway, ledger: SpendLedger, *, notify=None,
                 journal: Callable[[str, dict], None] | None = None, clock: Callable[[], float] = time.time,
                 retry_delay: float = 2.0, available: Callable[[], bool] | None = None) -> None:
        self.spec, self.gateway, self.ledger = spec, gateway, ledger
        self.notify, self.journal, self.clock = notify, journal, clock
        self.retry_delay = retry_delay
        self.capped: str | None = None
        self.provider_capped: tuple[str, str] | None = None   # (the provider's message, UTC day)
        # A rented machine is up only while Kite runs it (pods.py): no heartbeat while it is off, so the
        # gateway sees no worker for its models and may start it.
        self.available = available
        self.beating = False
        self.memory = (ThinkingMemory() if (spec.kind == "anthropic" and spec.keep_thinking)
                       or spec.protocol == "responses" else None)
        self.active = 0                       # jobs being answered now
        self.last_active = clock()            # when the last job started or ended (idle stop)

    async def beat(self) -> None:
        if self.available is not None and not self.available():
            if self.beating:                  # leave at once instead of after the heartbeat timeout
                self.beating = False
                await self.gateway.heartbeat(self.spec.worker_id, {
                    "ready": False, "draining": True, "slots": self.spec.slots,
                    "version": f"relay-{self.spec.kind}"})
            return
        self.beating = True
        reason = self.ledger.over_cap(self.spec, self.clock()) or self._provider_cap()
        if reason and reason != self.capped:
            self._record("launches", {"event": "capped", "worker": self.spec.worker_id, "reason": reason})
            if self.notify:
                self.notify(f"Kite: worker {self.spec.worker_id} hết hạn mức",
                            f"{reason}. Việc mới chuyển sang worker khác đang bật.", tags=("money_with_wings",))
        elif not reason and self.capped:
            self._record("launches", {"event": "resumed", "worker": self.spec.worker_id})
        self.capped = reason
        await self.gateway.heartbeat(self.spec.worker_id, {
            "ready": reason is None, "loaded_model": self.spec.models[0], "slots": self.spec.slots,
            "version": f"relay-{self.spec.kind}"})

    def _provider_cap(self) -> str | None:
        """The provider's own spend limit (its console's, not Kite's): held until 00:00 UTC, so Kite tries
        and tells the owner once a day. shortcut: raised in the console, it is used again after a restart."""
        if self.provider_capped and self.provider_capped[1] == _day(self.clock()):
            return (f"nhà cung cấp báo hết hạn mức chi ({self.provider_capped[0]}); Kite thử lại sau 00:00 UTC, "
                    "hoặc ngay khi khởi động lại gateway")
        self.provider_capped = None
        return None

    async def serve(self, job, session) -> None:
        self.active += 1
        self.last_active = self.clock()
        try:
            await self._serve(job, session)
        finally:
            self.active -= 1
            self.last_active = self.clock()

    async def _serve(self, job, session) -> None:
        call = responses_call if self.spec.protocol == "responses" else CALLS[self.spec.kind]
        error = None
        sent = [0]

        # Money first: hold this request's estimated maximum against the caps before spending
        # anything. A refused hold fails the job here — the provider is never called.
        estimate = self.spec.estimate(job.body) if self.spec.paid else 0.0
        reservation = self.ledger.reserve(self.spec, estimate, self.clock()) if self.spec.paid else None
        if self.spec.paid and reservation is None:
            self.gateway.complete(self.spec.worker_id, job.job_id, {
                "status": "error",
                "error": f"{self.spec.worker_id}: spend cap reached (a new request would pass it)"})
            return

        def sink(chunk: dict) -> bool:
            # In-process: the chunk goes straight to the client's stream (False: the client went away).
            if not self.gateway.add_chunks(self.spec.worker_id, job.job_id, sent[0], [chunk]):
                return False
            sent[0] += 1
            return True

        for attempt in range(2):
            try:
                response = await call(self.spec, job.body, session, sink,
                                      **({"memory": self.memory} if self.memory is not None else {}))
                break
            except RelayCancelled:
                # The provider was mid-answer when the client went away: it charged for what it
                # generated, so the hold settles at the estimate, like an answer without usage.
                self._settle_generated(reservation, estimate)
                return                        # the gateway already dropped the job
            except asyncio.CancelledError:
                # The serve task itself is going away: settle what was generated, then let it die.
                if sent[0]:
                    self._settle_generated(reservation, estimate)
                else:
                    self.ledger.release(reservation)
                raise
            except RelayError as exc:
                error = exc
                wait = self.retry_delay if exc.retry_after is None else exc.retry_after
                if exc.retryable and not attempt and not sent[0] and wait <= MAX_RETRY_AFTER:
                    await asyncio.sleep(wait)
                    continue
                if sent[0]:
                    self._settle_generated(reservation, estimate)   # broke mid-answer: still charged
                else:
                    self.ledger.release(reservation)
                self.gateway.complete(self.spec.worker_id, job.job_id,
                                      {"status": "error", "error": f"{self.spec.worker_id}: {exc}"})
                if exc.spend_limit:
                    self.provider_capped = (exc.spend_limit, _day(self.clock()))
                    await self.beat()         # stop taking jobs now and tell the owner
                return
            except Exception as exc:  # noqa: BLE001 - a provider payload bug must not hang the job or leak the hold
                # Anything the call raised that is not a RelayError (a converter choking on a
                # malformed provider answer, say): the job still finishes, the hold still
                # settles or releases, and the slot loop survives. The exception's text is
                # untrusted provider material, so only its type reaches the client.
                if sent[0]:
                    self._settle_generated(reservation, estimate)
                else:
                    self.ledger.release(reservation)
                self.gateway.complete(self.spec.worker_id, job.job_id, {
                    "status": "error",
                    "error": f"{self.spec.worker_id}: provider call failed ({type(exc).__name__})"})
                return
        else:     # pragma: no cover - the loop always breaks or returns
            raise AssertionError(error)
        usage = response.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        prompt_tokens = _token_count(usage.get("prompt_tokens"))
        completion_tokens = _token_count(usage.get("completion_tokens"))
        # No usage from the provider settles at the full estimate, never at zero: the provider
        # still charged for the answer, it just did not say how much. A usage it cannot have
        # meant (missing counts, strings, negatives, no prompt at all) counts as no usage.
        trustworthy = prompt_tokens is not None and prompt_tokens > 0 and completion_tokens is not None
        at_estimate = bool(self.spec.paid and not trustworthy)
        usd = estimate if at_estimate else self.spec.cost(usage)
        if reservation is not None:
            if usd:
                self.ledger.settle(reservation, usd, self.clock())
            else:
                self.ledger.release(reservation)
        elif usd:
            self.ledger.add(self.spec.worker_id, usd, self.clock())
        cached, written = cache_tokens(usage)
        record = {"worker": self.spec.worker_id, "model": job.model,
                  "upstream": self.spec.upstream_model(job.model), "tag": job.tag,
                  "prompt_tokens": prompt_tokens or 0,
                  "completion_tokens": completion_tokens or 0,
                  "cached_tokens": cached, "cache_write_tokens": written,
                  "usd": round(usd, 6), "estimated": at_estimate}
        if (self.spec.kind == "anthropic" or self.spec.protocol == "responses") and forced_tool(job.body):
            record["tool_choice_dropped"] = True      # the model may answer in text where a tool was forced
        if usage.get("speed"):
            record["speed"] = usage["speed"]          # Anthropic says which speed it ran at (fast mode)
        self._record("spend", record)
        self.gateway.complete(self.spec.worker_id, job.job_id, {"status": "ok", "response": response})
        if self.ledger.over_cap(self.spec, self.clock()):
            await self.beat()             # stop taking jobs now, not at the next heartbeat

    def _settle_generated(self, reservation: str | None, estimate: float) -> None:
        """Settle a hold at the full estimate: the provider generated (part of) an answer and
        charged for it, but no usage will ever arrive for it."""
        if reservation is not None:
            self.ledger.settle(reservation, estimate, self.clock())

    async def run(self, *, session_factory=None, beat_every: float = 20.0) -> None:
        import aiohttp

        async with (session_factory or aiohttp.ClientSession)() as session:
            async def beats() -> None:
                while True:
                    try:
                        await self.beat()
                    except Exception as exc:          # a heartbeat must never end the worker
                        print(f"kite relay {self.spec.worker_id}: {exc}")
                    await asyncio.sleep(beat_every)

            async def slot() -> None:
                while True:
                    if self.available is not None and not self.available():
                        # Waiting for jobs counts as being connected: a pod that is off must not look up.
                        await asyncio.sleep(min(beat_every, 1.0))
                        continue
                    job = await self.gateway.next_job(self.spec.worker_id, beat_every)
                    if job is not None:
                        await self.serve(job, session)

            await asyncio.gather(beats(), *(slot() for _ in range(self.spec.slots)))

    def _record(self, name: str, record: dict) -> None:
        if self.journal is None:
            return
        now = self.clock()
        try:
            self.journal(name, {"ts": round(now, 3), "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)),
                                **record})
        except Exception as exc:              # the journal must never break a request
            print(f"kite relay: journal error: {exc}")


def relay_specs(config) -> list[RelaySpec]:
    """RelaySpec for every enabled provider with adapter ``relay`` (secrets resolved here)."""
    from .config import resolve_secret

    specs = []
    for p in config.providers:
        if p.adapter != "relay" or not p.enabled or p.relay is None:
            continue
        r = p.relay
        key = resolve_secret(p.secrets["api_key"]) if p.secrets.get("api_key") else None
        specs.append(RelaySpec(p.effective_worker_id, r.kind, r.base_url, key, p.model_ids, dict(r.upstream),
                               slots=p.concurrency, price_in=r.price_in, price_out=r.price_out,
                               price_cached=r.price_cached, price_cache_write=r.price_cache_write,
                               cache_ttl=r.cache_ttl, keep_thinking=r.keep_thinking, speed=r.speed,
                               protocol=r.protocol,
                               daily_cap=r.daily_cap, monthly_cap=r.monthly_cap, timeout=r.timeout,
                               stream=r.stream, pod=r.pod, max_tokens=r.max_tokens))
    return specs


def internal_token() -> str:
    """A worker token for the gateway's bookkeeping; a relay worker never authenticates over HTTP."""
    return token_secrets.token_urlsafe(32)
