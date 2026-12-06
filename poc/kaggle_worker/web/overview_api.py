"""The Overview page's back end: the pieces GET /api/overview does not already give.

What already exists (``web/app.py``, untouched): ``GET /api/overview`` — gateway
status, the worker rows (config + gateway + spend against caps), queued/running
job counts, spend today/month totals, task counts + the 10 most recent tasks, and
the Kaggle quota check (``ctx.quota()``) verbatim. ``GET /api/chat/info`` is the
lead agent's live OpenCode state; ``/api/ws`` streams gateway status, journal
events and task activity.

This router is a thin shell over ``overview_store.build_overview_state()``:
every number below comes from that one call (spend, spend by brand, Kaggle GPU
quota, recent events, the pending-approval scan, the office queue) instead of
being recomputed here. The response SHAPES are unchanged from the first version
of this router, so the page and its tests keep working:

- ``GET /api/overview/cards`` — the four stat cards: tasks running, tasks
  queued, tasks awaiting approval, spend today, spend this month.
- ``GET /api/overview/spend-by-brand`` — this month's spend grouped by brand
  (``workers.brand_for`` + the spend ledger, UTC month like ``relay``),
  each row also carrying ``today_usd`` from the store.
- ``GET /api/overview/gpu-quota`` — Kaggle GPU quota: seconds used in the
  rolling 7-day window (``gateway.jsonl`` ``run_s``) against the configured
  total, plus the Kaggle CLI check (``ctx.quota()``) verbatim when the web was
  started with one. One addition (a superset, no old key changed): ``workers``
  — the per-worker breakdown from the store, so the page can draw one quota
  bar per Kaggle worker instead of parsing the CLI detail string.
- ``GET /api/overview/activity`` — tasks in progress (``app.task_activity``:
  QUEUED/LEASED/RUNNING with the step/worker from the task trace).
- ``GET /api/overview/recent-tasks`` — recent tasks (``ops.list_tasks``).
- ``GET /api/overview/recent-events`` — newest gateway events (at most 14,
  from ``gateway.jsonl``).
- ``GET /api/overview/office`` — the 3D office: the worker rows, the lead
  agent (its running tasks + whether the chat folder is set up), the knowledge
  store (``web/knowledge.list_documents``) and the tool store (Connect
  registry), and the queue.
- ``GET /api/overview/summary`` — all of the above in one call.

Three places where the old shape is kept deliberately instead of copying the
store verbatim (the store stays the standard; these are the router's contract):

- Running tasks are counted from ``ops.list_tasks()`` — the same live view
  ``GET /api/overview`` counts from. In production that is the same data: the
  real ``KiteOps.list_tasks`` reads the ``SQLiteSchedulerStore`` the store's
  patch scan reads (``mcp_server.py: KiteOps._store``). The store's own
  ``tasks.running`` (from the store file) is still computed, but the card
  follows ``/api/overview`` so the two can never disagree. The queued count
  comes from the same ops list (``QUEUED``), so it can never disagree with
  the activity feed either — the gateway's ``queued_jobs`` is a different
  number (jobs waiting at the gateway, not scheduler tasks) and stays in
  the office queue, not here.
- Spend is bucketed into day/month by the SPEND LEDGER's clock
  (``SpendLedger.clock``), not the app clock: the old code read
  ``ledger.spent()``, which uses the ledger clock. In production both clocks
  are ``time.time``; they only differ when a test fakes the app clock.
- When the gateway is down the office queue stays ``{"queued_jobs": None,
  "running_jobs": None}`` (unknown, not zero) as before; the store's
  ``office_state(None)`` reports 0/0 there. The router keeps the old
  "unknown is None" contract, the same convention the store itself uses for
  ``awaiting_approval``.

Two store behaviours the router now inherits (noted, not worked around):

- The GPU total is the SUM of the Kaggle providers' ``quota_gpu_seconds``
  (the store), where the first version took the MAX. With one Kaggle worker —
  every install so far — the two are identical.
- The store lists every provider with adapter ``pull`` as a Kaggle worker,
  enabled or not; the first version only counted enabled ones.

Mount (wave tích hợp, in ``create_app`` in ``web/app.py``, before the
``/{path:path}`` catch-all, next to the other Gói 4 routers)::

    from .overview_api import create_router as create_overview_router
    app.include_router(create_overview_router(ctx, auth))

``ctx`` is the ``WebContext`` of ``app.py``; ``auth`` is its ``auth(request)``
closure (raises 401/403), so session, CSRF, Origin and re-authentication
checks are exactly the other tabs'. Every route here is a read: no ``audit``
is needed, but the parameter is accepted so the mount call matches the other
routers. Where a real source is missing the field is ``None`` with a
``"chưa có dữ liệu thật"`` note — never a made-up number.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Request

from . import knowledge as know
from . import workers as wk
from .overview_store import build_overview_state
from .overview_store import recent_events as _store_recent_events

# Kaggle's weekly GPU quota, in seconds (30 hours), as configured per provider
# (``quota.gpu_seconds``); the window the page shows is the rolling 7 days.
GPU_QUOTA_WINDOW_SECONDS = 7 * 86400
RUNNING_STATES = ("LEASED", "RUNNING")     # QUEUED waits; only these two run
QUEUED_STATES = ("QUEUED",)                # tasks waiting to be leased
MAX_EVENTS = 14


async def _gateway_status_async(ctx: Any) -> dict | None:
    try:
        status = await ctx.gateway("GET", "/status", None)
    except Exception:
        return None
    # A garbled non-dict body is "gateway down", not a status the summary
    # route may subscript (U5 Pha 4; same rule as app.gateway_status).
    return status if isinstance(status, dict) else None


def _ledger(ctx: Any) -> Any:
    try:
        return ctx.ledger()
    except Exception:
        return None


def _config(ctx: Any) -> Any:
    try:
        return ctx.config()
    except Exception:
        return None


def _auto_click(ctx: Any) -> Callable[[str], bool]:
    """Same as ``app._auto_click``: whether Kite clicks Save Version itself, per worker."""
    from ..browser import auto_click_on

    return lambda worker: auto_click_on(ctx.state_dir, worker)


async def _tasks(ctx: Any, limit: int = 50) -> list[dict]:
    try:
        return await ctx.ops().list_tasks(limit=max(1, min(limit, 50)))
    except Exception:
        return []


# ------------------------------------------------------------------ the one store call
def _scheduler_tasks(ctx: Any) -> list[dict]:
    """Scheduler rows for the store's patch scan (same read as ``workspace_api``:
    the store file is opened and closed again; no store file yet means no queue)."""
    ops = ctx.ops()
    db_path = getattr(ops, "db_path", None)
    if db_path is None or not Path(db_path).is_file():
        return []
    from ..store import SQLiteSchedulerStore

    store = SQLiteSchedulerStore(db_path)
    try:
        return store.list_tasks()
    finally:
        store.close()


class _StoreAdapter:
    """The scheduler store as the store's task scan uses it: only ``list_tasks()``."""

    def __init__(self, tasks: list[dict]):
        self._tasks = tasks

    def list_tasks(self) -> list[dict]:
        return self._tasks


def _scheduler_store(ctx: Any) -> _StoreAdapter:
    """The scheduler store for the store call; an empty list when it cannot be read."""
    try:
        return _StoreAdapter(_scheduler_tasks(ctx))
    except Exception:
        return _StoreAdapter([])


_LEDGER_UNSET = object()


def _state(ctx: Any, status: dict | None, ledger: Any = _LEDGER_UNSET) -> dict:
    """One ``build_overview_state()`` call: the single source for every endpoint below.

    ``now`` is the app clock (``ctx.clock()`` — the Kaggle window and the patch
    scan follow it, as before). Spend is bucketed by the spend ledger's own
    clock (``SpendLedger.clock``); in production it is the same ``time.time``.
    Synchronous (journal/store scans): callers run it in a thread (Việc 8).
    ``ledger`` may be passed precomputed so one request reads the spend
    journal once instead of once per consumer."""
    config = _config(ctx)
    if ledger is _LEDGER_UNSET:
        ledger = _ledger(ctx)
    try:
        journal = ctx.journal()
    except Exception:
        journal = None
    try:
        now = ctx.clock()
    except Exception:
        now = time.time()
    spend_now = None
    try:
        clock = getattr(ledger, "clock", None)
        if callable(clock):
            spend_now = clock()
    except Exception:
        spend_now = None
    return build_overview_state(
        spend_path=Path(ctx.state_dir) / "spend.sqlite3",
        journal=journal,
        scheduler_store=_scheduler_store(ctx),
        config=config,
        gateway_status=status,
        state_dir=getattr(ctx, "state_dir", None),
        ledger=ledger,
        now=now,
        spend_now=spend_now,
    )


# ------------------------------------------------------------------ the four stat cards
async def _cards(ctx: Any, tasks: list[dict] | None = None, state: dict | None = None) -> dict:
    """Running tasks from the ops list (the ``/api/overview`` view); spend and
    pending approval from the store."""
    if tasks is None:
        tasks = await _tasks(ctx)
    if state is None:
        state = await asyncio.to_thread(_state, ctx, None)
    pending = state["tasks"]["awaiting_approval"]
    # Only dict rows are tasks (U5 Pha 4): a garbled entry must not crash
    # the cards count on ``t.get``.
    rows = [t for t in tasks if isinstance(t, dict)]
    return {
        "running_tasks": sum(1 for t in rows if t.get("state") in RUNNING_STATES),
        "queued_tasks": sum(1 for t in rows if t.get("state") in QUEUED_STATES),
        "pending_approval": pending,
        "spend_today_usd": state["spend"]["today_usd"],
        "spend_month_usd": state["spend"]["month_usd"],
        "note": None if pending is not None
                else "chưa có dữ liệu thật: không đọc được danh sách chờ duyệt",
    }


# ------------------------------------------------------------------ spend by brand, this month
def _spend_by_brand(ctx: Any, config: Any, state: dict) -> list[dict]:
    """This month's USD per brand, highest spend first — the store's rows in
    the shape ``{brand, today_usd, month_usd, workers}`` (``today_usd`` is the
    store's per-brand today figure, not recomputed here; workers from config;
    a brand the store reports for a worker deleted from config, "Đã xóa",
    has no workers).

    The old shape lists EVERY configured brand, zeros included; the store only
    lists brands with spend > 0 — so configured brands the store leaves out
    are padded here with ``month_usd`` 0.0 (and ``today_usd`` 0.0) at the end,
    in brand order.
    """
    brand_workers: dict[str, list[str]] = {}
    for provider in (getattr(config, "providers", None) or []):
        brand_workers.setdefault(wk.brand_for(provider), []).append(provider.effective_worker_id)
    rows = [{"brand": row["brand"], "today_usd": row["today_usd"], "month_usd": row["month_usd"],
             "workers": sorted(brand_workers.get(row["brand"], []))}
            for row in state["spend_by_brand"]]
    seen = {row["brand"] for row in rows}
    for brand in sorted(brand_workers):
        if brand not in seen:
            rows.append({"brand": brand, "today_usd": 0.0, "month_usd": 0.0,
                         "workers": sorted(brand_workers[brand])})
    return rows


# ------------------------------------------------------------------ Kaggle GPU quota
async def _gpu_quota(ctx: Any, config: Any, state: dict | None = None) -> dict:
    """Seconds of Kaggle GPU used in the rolling 7 days / configured total.

    ``used_seconds``/``total_seconds`` come from the store (journal-measured
    ``run_s`` in the window against the summed ``quota.gpu_seconds``). It is
    model-run time, not Kaggle's own meter: the authoritative remainder is the
    Kaggle CLI check (``ctx.quota()``), passed through verbatim in
    ``kaggle_cli`` when the web was started with one. ``workers`` is the
    store's per-worker breakdown, so the page draws one bar per Kaggle worker
    from BE-computed seconds instead of parsing the CLI detail string.
    Without a Kaggle provider there is no quota to show.
    """
    kaggle_cli = None
    state_task = (asyncio.create_task(asyncio.to_thread(_state, ctx, None))
                  if state is None else None)
    if getattr(ctx, "quota", None) is not None:
        try:
            from .monitor import finite_json

            kaggle_cli = finite_json(await ctx.quota())
        except Exception:
            kaggle_cli = None
    if state_task is not None:
        state = await state_task
    gpu = state["kaggle_gpu"]
    workers = gpu["workers"]
    total = gpu["total_quota_gpu_seconds"]
    if not workers or not total:
        return {"used_seconds": None, "total_seconds": None, "remaining_seconds": None,
                "window_seconds": GPU_QUOTA_WINDOW_SECONDS, "kaggle_cli": kaggle_cli,
                "workers": [],
                "note": "chưa có dữ liệu thật: chưa có worker Kaggle đang bật có quota GPU"}
    used = gpu["total_used_gpu_seconds"]
    return {"used_seconds": used, "total_seconds": total,
            "remaining_seconds": round(max(total - used, 0.0), 1),
            "window_seconds": gpu["window_seconds"], "kaggle_cli": kaggle_cli,
            "workers": workers,
            "note": None if kaggle_cli is not None
                    else "chưa có dữ liệu thật từ Kaggle CLI: số giây đã dùng đo từ gateway.jsonl, "
                         "chưa đối chiếu được với đồng hồ quota của Kaggle"}


# ------------------------------------------------------------------ activity, recent tasks, events
def _activity(ctx: Any, tasks: list[dict]) -> list[dict]:
    """What each queued/running task is doing now (``app.task_activity``)."""
    from .app import task_activity

    return task_activity(ctx, tasks)


def _recent_events(ctx: Any, limit: int = MAX_EVENTS) -> list[dict]:
    """Newest gateway events first, at most ``limit`` (default 14) — the store's
    ``recent_events`` over the same journal."""
    try:
        return _store_recent_events(ctx.journal(), max(1, min(limit, 50)))
    except Exception:
        return []


# ------------------------------------------------------------------ the 3D office
def _office(ctx: Any, status: dict | None, tasks: list[dict], state: dict | None = None) -> dict:
    """The office: workers, lead agent, knowledge store, tool store, queue.

    The queue comes from the store's office state; the worker rows, the lead
    agent's tasks, the knowledge/tool counts have no store equivalent and stay
    as before. Gateway down keeps the old contract — queue ``None`` (unknown),
    not the store's 0/0 (see the module docstring).
    """
    if state is None:
        state = _state(ctx, status)
    config = _config(ctx)
    rows: list[dict] = []
    if config is not None:
        try:
            rows = wk.worker_rows(config, status, _ledger(ctx), _auto_click(ctx))
        except Exception:
            rows = []
    activity = _activity(ctx, tasks)
    chat_ready = bool(ctx.chat_dir and (ctx.chat_dir / "opencode.json").is_file()) \
        if getattr(ctx, "chat_dir", None) else False
    try:
        docs = know.list_documents(ctx.state_dir)
        knowledge = {"documents": len(docs),
                     "by_status": dict(Counter(str(d.get("status") or "ready") for d in docs))}
    except Exception:
        knowledge = {"documents": None, "by_status": {},
                     "note": "chưa có dữ liệu thật: không đọc được kho tri thức"}
    try:
        from .. import connect as engine

        registry = engine.load_registry(ctx.state_dir)
        tools = {"mcp": len(registry.get("mcp") or []), "skills": len(registry.get("skills") or []),
                 "platforms": len(registry.get("platforms") or [])}
    except Exception:
        tools = {"mcp": None, "skills": None, "platforms": None,
                 "note": "chưa có dữ liệu thật: không đọc được registry kho công cụ"}
    if status is None:
        queue = {"queued_jobs": None, "running_jobs": None, "gateway_up": False}
    else:
        office_state = state["office"]
        queue = {"queued_jobs": office_state["queue"]["queued_jobs"],
                 "running_jobs": office_state["queue"]["running_jobs"],
                 "gateway_up": True}
    return {
        "workers": [{**row,
                     "current_task": next((a for a in activity if a.get("worker") == row["id"]), None)}
                    for row in rows],
        "lead_agent": {"busy_tasks": len(activity),
                       "current_task": activity[0] if activity else None,
                       "chat_ready": chat_ready},
        "knowledge": knowledge,
        "tools": tools,
        "queue": queue,
    }


# ------------------------------------------------------------------ router
def create_router(ctx: Any, auth: Callable[[Request], Any], audit: Any = None) -> APIRouter:
    """The Overview router; mounted into ``create_app`` by the wave integrator.

    ``audit`` is accepted (like the other routers) but unused: every route
    here is a read.
    """
    router = APIRouter()

    async def _gather() -> tuple[dict | None, list[dict]]:
        # Việc 8: gateway status and the task list are independent.
        return await asyncio.gather(_gateway_status_async(ctx), _tasks(ctx))

    # Việc 8: the Overview burst (cards + spend-by-brand + gpu-quota) each
    # computed the same overview state — three journal/store scans racing
    # for the same CPU. One shared computation serves the burst, with
    # stale-while-revalidate on top: once a state exists, requests return
    # it immediately and a background task refreshes it when it is 2s old
    # (the page polls every 10s, so figures converge within one poll).
    # Waiting for the recompute instead made the burst's latency the
    # recompute's scheduling latency: the scan itself is ~10ms of CPU, but
    # measured 1.7s while the browser was building the 3D office on the
    # same 1.5-CPU VM (perf-verify, Việc 8). The first call after startup
    # still computes synchronously — there is no stale state to serve.
    _shared: dict[str, Any] = {"at": 0.0, "task": None, "state": None, "ledger": None}

    async def _shared_state() -> tuple[dict, Any]:
        async def compute() -> tuple[dict, Any]:
            try:
                ledger = await asyncio.to_thread(_ledger, ctx)
                state = await asyncio.to_thread(_state, ctx, None, ledger)
            except Exception:
                if _shared["state"] is None:
                    raise
                # Keep serving the last good state; stamp it so a failing
                # refresh retries at most every 2s instead of every request.
                # Log it: a refresh that keeps failing must not fail silently.
                logging.getLogger(__name__).exception("overview state refresh failed")
                _shared["at"] = time.monotonic()
                return _shared["state"], _shared["ledger"]
            _shared.update(state=state, ledger=ledger, at=time.monotonic())
            return state, ledger

        task = _shared["task"]
        if _shared["state"] is not None:
            if (task is None or task.done()) and time.monotonic() - _shared["at"] >= 2.0:
                _shared["task"] = asyncio.create_task(compute())
            return _shared["state"], _shared["ledger"]
        if task is not None and not task.done():
            return await task
        task = asyncio.create_task(compute())
        _shared["task"] = task
        return await task

    @router.get("/api/overview/cards")
    async def cards(request: Request):
        auth(request)
        state, _ledger_value = await _shared_state()
        return await _cards(ctx, None, state)

    @router.get("/api/overview/spend-by-brand")
    async def spend_by_brand(request: Request):
        auth(request)
        config = _config(ctx)
        # One ledger read serves both the state and the note (Việc 8: the
        # handler used to build the ledger twice, on the event loop).
        state, ledger = await _shared_state()
        return {"brands": _spend_by_brand(ctx, config, state),
                "note": None if config is not None and ledger is not None
                        else "chưa có dữ liệu thật: không đọc được cấu hình hoặc sổ chi"}

    @router.get("/api/overview/gpu-quota")
    async def gpu_quota(request: Request):
        auth(request)
        state, _ledger_value = await _shared_state()
        return await _gpu_quota(ctx, _config(ctx), state)

    @router.get("/api/overview/activity")
    async def activity(request: Request):
        auth(request)
        _status, tasks = await _gather()
        return {"activity": await asyncio.to_thread(_activity, ctx, tasks)}

    @router.get("/api/overview/recent-tasks")
    async def recent_tasks(request: Request, limit: int = 10):
        auth(request)
        return {"tasks": await _tasks(ctx, limit)}

    @router.get("/api/overview/recent-events")
    async def recent_events(request: Request, limit: int = MAX_EVENTS):
        auth(request)
        return {"events": await asyncio.to_thread(_recent_events, ctx, limit)}

    @router.get("/api/overview/office")
    async def office(request: Request):
        auth(request)
        status, tasks = await _gather()
        return await asyncio.to_thread(_office, ctx, status, tasks)

    @router.get("/api/overview/summary")
    async def summary(request: Request):
        auth(request)
        status, tasks = await _gather()
        config = _config(ctx)
        state = await asyncio.to_thread(_state, ctx, status)
        # _office/_activity read task traces and documents: in threads, and
        # concurrently with the quota call inside _gpu_quota.
        office_task = asyncio.create_task(asyncio.to_thread(_office, ctx, status, tasks, state))
        activity_task = asyncio.create_task(asyncio.to_thread(_activity, ctx, tasks))
        gpu_quota = await _gpu_quota(ctx, config, state)
        return {"gateway_up": status is not None,
                "cards": await _cards(ctx, tasks, state),
                "spend_by_brand": _spend_by_brand(ctx, config, state),
                "gpu_quota": gpu_quota,
                "activity": await activity_task,
                "recent_tasks": tasks[:10],
                "recent_events": state["events"],
                "office": await office_task}

    return router
