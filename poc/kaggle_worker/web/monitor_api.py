"""GET /api/monitor-page — the Giám sát page's back end (UI rebuild, BE lane).

One payload: per-service health, the service graph, the merged
"Chi phí, ngưỡng & cảnh báo" table, the alert rules + history, and the
system-wide cost limits (``limits``: the ``system`` + ``progress`` blocks
of ``GET /api/settings/limits``, folded in so the page does not fetch that
endpoint separately — the settings route itself stays for the Settings
page). Nothing here
evaluates an alert rule or sends anything (evaluation with its
ntfy send stays in ``GET /api/monitor`` / the 5-minute job, ``web/monitor.py`` +
``web/monitor_alerts.py``) — this endpoint only *reports* the current value of
each rule against its threshold. The one write it does make is recording this
round's live probe results into ``monitor_store`` health history (see below);
it never writes history, rules, or thresholds.

Mount (wave tích hợp, in ``create_app`` in ``app.py``, before the ``/{path:path}``
catch-all, next to the other Gói 4 routers)::

    from .monitor_api import create_router as create_monitor_router
    app.include_router(create_monitor_router(ctx, auth, audit))

Write routes for the store (``set_threshold`` / ``record_alert``) are DELIBERATELY
NOT added (REDO-100 lane giam-sat-be, 30/11/2026 — BLOCKED, needs a product
decision): no FE consumer exists — ``MonitorAlerts.tsx`` posts alert rules to
``POST /api/monitor/alerts`` (the ``alerts.json`` engine, ``monitor_alerts.py``),
never to the store — and stored thresholds are report-only by design (they never
fire; only ``evaluate_and_notify`` fires). A write route would either let users
define thresholds that silently never fire, or quietly create a second firing
set; and an HTTP ``record_alert`` would let any authenticated session fabricate
alert history, which only the engine should write. Deciding needs: who calls
these routes, whether stored thresholds should fire, and audit logging for the
writes. Until then the store is written only by this router's probe recording
(health history) and by tests.

Latency-history limit: health history is recorded ONLY when this endpoint (or
``/api/monitor/services``, which builds the same payload) is hit — i.e. only
while someone has the Giám sát page open. There is no periodic job recording
latency history, so a gap in the stored history means "nobody looked", never
"everything was fine".

Routes: ``GET /api/monitor-page`` and ``GET /api/monitor/services`` (no prefix
beyond the path itself).

``GET /api/monitor/services`` is the FE-facing contract: it returns the same 11
live-probed services *already normalized* to exactly what
``web/src/pages/Monitor.api.ts`` ``normalizeServices`` produces from the raw rows
— status in the FE vocabulary (``healthy`` / ``error`` / ``off`` / ``unknown``, all keys of
the FE ``STATUS_COLOR`` map), ``last_error`` the message string (or ``null``),
never the ``{at, message}`` object, id ``kaggle-browser`` (not
``kaggle_browser``), and ``uptime_seconds`` derived from the raw ``uptime_ms``
(a real number for Postgres, ``null`` where no service exposes a start time).
``GET /api/monitor-page`` keeps the raw probe vocabulary (``ok`` / ``down`` /
``unknown`` / ``not_configured``, object ``last_error``, ``uptime_ms``) — the FE
normalizes that branch itself. The two endpoints therefore disagree on purpose,
and the FE must treat an already-normalized payload as pass-through
(``normalizeServices`` idempotent): until it does, the services fallback branch
maps every normalized status to ``unknown`` — the page branch is tried first, so
this only bites the fallback, but the FE lane must fix it before this ships.
``edges`` is ALWAYS a list on the services endpoint (the same 18 normalized
edges; ``[]`` when there are none — never ``null``, gap 9.7): the map never has
to guess whether "no edges" means "not loaded yet".

Two sources, one job each (parent decision, wave 2):

- ``web/monitor_store.py`` (SQLite ``<state>/monitor/monitor.sqlite3``) is the
  STATE: health history, stored thresholds, stored alert history. This router
  reads it when it has data — past probes enrich ``uptime_note`` (and fill a
  missing ``latency_ms`` from the last stored probe, marked as stored) — and
  records each round's live probe results into it for the next read.
- ``web/monitor.py`` + ``web/monitor_alerts.py`` (``alerts.json``) stay the
  ALERT ENGINE: live probes, per-worker costs, and the rules that actually fire.
  Stored thresholds are reported alongside the engine rules (``source`` tells
  them apart: ``"store"`` vs ``"alerts.json"``) but are never evaluated here;
  firing still belongs to ``evaluate_and_notify`` only. There is no second,
  parallel set of thresholds that fires — the store only keeps definitions.

Reused, never re-invented (Gói 8):

- per-worker cost/quota rows come from ``web/monitor.py`` (``_workers_and_values``),
  the same computation ``GET /api/monitor`` reports — relay spend per token, Kaggle
  GPU seconds against the weekly quota (journal, last 7 days), RunPod hours from
  journal ``spend`` records;
- alert rules + history come from ``web/monitor_alerts.py`` (``load_state``);
- gateway liveness comes from the gateway's ``/status`` via ``ctx.gateway``;
- the Temporal probe reuses ``doctor.py``'s address split (``_host_port``) and its
  TCP probe shape; the Docker probe reuses its compose guard (``stack.in_compose``)
  and its ``docker version`` check; the Kaggle-browser probe reuses
  ``doctor.browser_missing``; the "lỗi gần nhất" of the gateway/workers comes from
  the journal (``journal.read("gateway")`` request errors + ``launch_summary``).

Honest gaps — every field the page asks for that has no real data source is
``null`` with an explicit ``*_note`` saying so, never a made-up number:

- ``uptime_ms`` is a real number only for Postgres: the probe connects to
  Postgres and reads ``now() - pg_postmaster_start_time()`` (see
  ``_pg_uptime_probe``). Every other service stays ``null``: no other service
  exposes its start time through an API the web can call (gateway ``/status``
  carries no ``started_at``, the web records none, a TCP probe returns no
  uptime, Docker ``version`` none);
- Postgres is probed over a real connection first (the web store's own engine
  when it is Postgres, else ``KITE_WEB_DB``, else libpq ``PG*`` env, else
  loopback ``127.0.0.1`` — the stack publishes Postgres there,
  ``deploy/stack/compose.yaml``). Only when that connection fails does the
  endpoint fall back to ``pg_isready -h postgres`` (the same check Compose
  itself uses in its healthcheck): ``ok`` without uptime when it answers,
  ``unknown`` when it does not answer outside a Compose deployment, ``down``
  only inside one (where ``postgres`` is Kite's own database); a bare TCP
  connect is NOT used, it false-positives on any open port;
- there is NO 14-day cost series in this payload (the old "Chi phí 14 ngày" chart
  is gone by design): the costs table is the current month/day per worker only.

The 18 graph edges are directed and each carries the code that proves the link
(``EDGES`` below): Web -> Gateway / Temporal / Kho kiến thức / ntfy / Trình duyệt
Kaggle; Gateway -> Relay / RunPod / Kaggle / Trình duyệt Kaggle; Kaggle / RunPod /
Relay -> Gateway (pull heartbeat + ``relay.py`` ``gateway.heartbeat``); Sandbox ->
Gateway (sandbox agents call it on ``gateway_host``, ``config.py`` SandboxConfig)
and Sandbox <-> Temporal (the workflow worker runs the container, ``backend.py``
``_docker``; the container heartbeats Temporal while it works); Temporal ->
Gateway (``backend.py`` ``_gateway_cancel``) and Temporal -> Postgres
(``deploy/compose.yaml``: the Temporal server stores its state in Postgres);
Trình duyệt Kaggle -> Kaggle (it opens kaggle.com and starts the kernel).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import socket
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable

from fastapi import APIRouter, Request

from ..journal import iso

try:
    import psycopg  # noqa: F401  (Việc 8: pay the driver import at startup,
    # not on the first /api/monitor-page after a restart — measured 2.7s cold)
except ImportError:  # the driver is optional; the probe reports unknown without it
    psycopg = None  # type: ignore[assignment]

# ------------------------------------------------------------------ statuses
OK = "ok"                    # the probe answered
DOWN = "down"                # configured, probed, did not answer
UNKNOWN = "unknown"          # no usable probe from the web process (see the detail)
NOT_CONFIGURED = "not_configured"

UPTIME_NOTE = "chưa có dữ liệu thật: {reason}"

# ------------------------------------------------------------------ the graph
# (from, to, label, evidence) — 18 directed edges, each backed by real code.
EDGES: tuple[tuple[str, str, str, str], ...] = (
    ("web", "gateway", "gọi /status + chat",
     "web/app.py: gateway_status() + ctx.gateway"),
    ("web", "temporal", "giao task qua Temporal",
     "backend.py: CodingRun (Temporal workflow) qua ctx.ops()"),
    ("web", "knowledge", "đọc / tìm tài liệu",
     "web/knowledge.py: list_documents; knowledge_index.py: search"),
    ("web", "ntfy", "gửi cảnh báo",
     "web/monitor_alerts.py: _send_alert -> notify.send"),
    ("web", "kaggle_browser", "đặt tự bấm (auto-click)",
     "web/app.py: set_auto_click; browser.py: auto_click_on"),
    ("gateway", "relay", "gọi API relay",
     "relay.py: RelayWorker (gateway gọi OpenAI-compatible API)"),
    ("gateway", "runpod", "gọi pod + quản lý qua RunPod API",
     "pods.py: RunPodClient + PodController"),
    ("gateway", "kaggle", "giao việc + cấp /worker/code",
     "gateway.py: code(); ModelGateway.status()"),
    ("kaggle", "gateway", "long-poll + heartbeat",
     "config.py: pull = long-polls the gateway; gateway: seconds_since_heartbeat"),
    ("runpod", "gateway", "worker trên pod heartbeat",
     "relay.py: gateway.heartbeat (pod chạy cùng code worker relay)"),
    ("relay", "gateway", "heartbeat",
     "relay.py: gateway.heartbeat (beat)"),
    ("sandbox", "gateway", "agent trong sandbox gọi gateway",
     "config.py: SandboxConfig gateway_host; sbx.gateway_asker"),
    ("temporal", "gateway", "hủy request model ở gateway",
     "backend.py: _gateway_cancel"),
    ("temporal", "postgres", "lưu trạng thái workflow",
     "deploy/compose.yaml: temporal dùng DB postgres12"),
    ("temporal", "sandbox", "workflow worker chạy container",
     "backend.py: _docker"),
    ("sandbox", "temporal", "container heartbeat về Temporal",
     "backend.py: chạy container, heartbeating Temporal while it works"),
    ("gateway", "kaggle_browser", "phục vụ trình duyệt Kite",
     "gateway.py: create_app(browser=...); /kite/browser/token"),
    ("kaggle_browser", "kaggle", "mở kaggle.com, bật kernel",
     "doctor.py: trình duyệt Kite cho launch.via browser; launcher.py"),
)

SERVICE_IDS = ("gateway", "web", "temporal", "postgres", "relay", "runpod", "kaggle",
               "sandbox", "kaggle_browser", "knowledge", "ntfy")

SERVICE_LABELS = {
    "gateway": "Gateway", "web": "Web", "temporal": "Temporal", "postgres": "Postgres",
    "relay": "Worker Relay", "runpod": "Worker RunPod", "kaggle": "Worker Kaggle",
    "sandbox": "Sandbox Docker", "kaggle_browser": "Trình duyệt Kaggle",
    "knowledge": "Kho kiến thức", "ntfy": "ntfy",
}


# ------------------------------------------------------------------ normalized contract
# What GET /api/monitor/services returns: exactly what FE `normalizeServices`
# (web/src/pages/Monitor.api.ts) produces from the raw probe rows. Mirror that
# function, do not invent a second mapping: ok -> healthy, down -> error,
# not_configured -> off (the system KNOWS the cause — nothing configured /
# nothing using it — so the badge says "Tắt", never "Chưa rõ"; V6-7),
# unknown -> unknown. Every value here is a key of the FE `STATUS_COLOR` map;
# `last_error` is the message string, never the object.
FE_SERVICE_IDS = tuple("kaggle-browser" if s == "kaggle_browser" else s
                       for s in SERVICE_IDS)
NORMALIZED_STATUSES = ("healthy", "error", "off", "unknown")


def normalize_service_id(service_id: str) -> str:
    """``kaggle_browser`` -> ``kaggle-browser`` (FE ``SERVICE_DEFS``); the rest unchanged."""
    return "kaggle-browser" if service_id == "kaggle_browser" else service_id


def normalize_service_status(status: str) -> str:
    """Raw probe vocabulary -> FE ``ServiceStatus`` (mirror of FE ``normalizeServices``).

    ``not_configured`` is a KNOWN state (no worker configured, ntfy topic
    empty, browser unused), so it maps to ``off`` ("Tắt") — mapping it to
    ``unknown`` made the badge say "Chưa rõ" next to a detail that states
    the exact cause (V6-7, node-truth sweep on the fresh deploy)."""
    if status == OK:
        return "healthy"
    if status == DOWN:
        return "error"
    if status == NOT_CONFIGURED:
        return "off"
    return "unknown"


def normalize_service(service: dict[str, Any]) -> dict[str, Any]:
    """One raw probe row -> the FE ``ServicesData`` shape (``Monitor.api.ts``).

    ``uptime_seconds`` comes from the raw ``uptime_ms`` (a real number for
    Postgres, ``None`` where the probe has no start time — the same conversion
    FE ``normalizeServices`` makes); ``detail`` is the probe's own cause text
    and ``uptime_note`` travels in its own field — merging the note INTO
    ``detail`` (the old behaviour) made the fallback endpoint show the
    generic uptime sentence instead of the probe cause on every node (V6-4
    fixed the FE side, V6-9/V6-7 this side). When the probe recorded no
    ``detail``, the cause still has to reach the page (V6-9b): the
    ``last_error`` message when there is one, else an honest sentence from
    the probe status — an empty ``detail`` made the FE fall back to
    ``uptime_note``, so both the detail and last-error columns showed the
    generic uptime sentence next to an error badge. A healthy service with
    no probe detail keeps ``None`` (the uptime sentence is not detail). A
    ``last_error`` that is already a string passes through; the
    ``{at, message}`` object becomes its message.
    """
    last_error = service.get("last_error")
    if isinstance(last_error, dict):
        message = last_error.get("message")
    elif isinstance(last_error, str):
        message = last_error
    else:
        message = None
    # An empty/whitespace message is no message: passing "" through made
    # the FE render a blank last-error cell instead of the cause (V6-9b).
    message = message if isinstance(message, str) and message.strip() else None
    latency = service.get("latency_ms")
    uptime_ms = service.get("uptime_ms")
    # A non-finite measurement is no measurement: inf/NaN would serialize
    # as invalid JSON tokens the browser cannot parse (U5 Pha 4).
    def _finite_number(value: Any) -> bool:
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and value == value and value not in (float("inf"), float("-inf")))

    uptime_seconds = (round(float(uptime_ms) / 1000, 3)
                      if _finite_number(uptime_ms) else None)
    detail = service.get("detail")
    # Whitespace-only detail is empty detail (V6-9b): it must not win over
    # the recorded cause or leave the detail column blank.
    detail = detail if isinstance(detail, str) and detail.strip() else None
    status = normalize_service_status(str(service.get("status") or ""))
    if detail is None:
        if message is not None:
            detail = message
        elif status == "error":
            detail = ("Đầu đo báo dịch vụ không trả lời nhưng không ghi "
                      "nguyên nhân chi tiết.")
        elif status == "off":
            detail = "Dịch vụ chưa được cấu hình."
        elif status == "unknown":
            detail = "Chưa đo được trạng thái dịch vụ này."
    uptime_note = service.get("uptime_note")
    return {"id": normalize_service_id(str(service.get("id") or "")),
            "status": status,
            "latency_ms": latency if _finite_number(latency) else None,
            "uptime_seconds": uptime_seconds,
            "uptime_note": uptime_note if isinstance(uptime_note, str) else None,
            "last_error": message,
            "detail": detail}


def normalized_edges(edges: Iterable[tuple[str, str, str, str]] = EDGES) -> list[dict[str, str]]:
    """The graph edges in FE ids, ALWAYS a list — never null (gap 9.7).

    Even an empty input returns ``[]``, so the FE never has to guess whether "no
    edges" means "not loaded yet". Edges touching an unknown node are dropped,
    like FE ``normalizeMonitorPage`` does.
    """
    known = set(FE_SERVICE_IDS)
    out: list[dict[str, str]] = []
    for frm, to, label, evidence in edges:
        f, t = normalize_service_id(frm), normalize_service_id(to)
        if f in known and t in known:
            out.append({"from": f, "to": t, "label": label, "evidence": evidence})
    return out


# ------------------------------------------------------------------ probes
@dataclass
class PgProbe:
    """One Postgres uptime probe result (``_pg_uptime_probe``).

    ``target`` is ``host:port/db`` only — never a user name or password;
    ``error`` is sanitized (candidate passwords stripped) and truncated.
    """

    ok: bool
    uptime_seconds: float | None = None
    started_at: str | None = None
    latency_ms: float | None = None
    target: str = ""
    error: str = ""


@dataclass
class Probes:
    """Everything that touches the machine, replaceable in tests (like doctor.Probes).

    ``tcp`` returns ``(connected, latency_ms)``; ``run`` returns ``(exit_code, output)``;
    ``pg_uptime`` takes the web context and returns a :class:`PgProbe`.
    """

    tcp: Callable[[str, int, float], tuple[bool, float | None]] = field(default=None)  # type: ignore[assignment]
    run: Callable[[list[str], float], tuple[int, str]] = field(default=None)  # type: ignore[assignment]
    browser_missing: Callable[[], str] = field(default=None)  # type: ignore[assignment]
    # Live browser-session status (gateway ``GET /kite/browser/status``):
    # takes the web context, returns the status dict (or an awaitable of
    # it); ``None`` = ask ``ctx.gateway`` directly (the production path).
    browser_status: Callable[[Any], Any] = field(default=None)  # type: ignore[assignment]
    list_documents: Callable[[Path], list[dict]] = field(default=None)  # type: ignore[assignment]
    user_count: Callable[[Any], int] = field(default=None)  # type: ignore[assignment]
    pg_uptime: Callable[[Any], PgProbe] = field(default=None)  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.tcp is None:
            self.tcp = _tcp_timed
        if self.run is None:
            self.run = _run
        if self.browser_missing is None:
            from ..doctor import browser_missing

            self.browser_missing = browser_missing
        if self.list_documents is None:
            from .knowledge import list_documents

            self.list_documents = list_documents
        if self.user_count is None:
            self.user_count = lambda store: store.user_count()
        if self.pg_uptime is None:
            self.pg_uptime = _pg_uptime_probe_cached


def _tcp_timed(host: str, port: int, timeout: float) -> tuple[bool, float | None]:
    """TCP connect, timed (``doctor._tcp`` shape, plus the latency the page shows)."""
    start = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, round((time.perf_counter() - start) * 1000, 1)
    except OSError:
        return False, None


# Việc 8: the docker CLI spawn is the monitor page's most expensive probe
# (measured 685ms for `docker version` alone on the loaded VM, dominating
# /api/monitor-page). The daemon's presence and version change on human
# timescales and the page polls every few seconds, so the docker probes
# answer from a 30s cache; a daemon that starts or stops shows within one
# cache window. Only the default probe is cached — tests inject their own
# `run` and never see this. Doctor keeps fresh probes (it is the owner's
# explicit "check now" button).
_DOCKER_PROBE_TTL_SECONDS = 30.0
_DOCKER_PROBE_CACHE: dict[tuple[str, ...], tuple[float, tuple[int, str]]] = {}


def _is_docker_probe(command: list[str]) -> bool:
    # pg_isready rides the same cache: it is the Postgres fallback spawn and
    # its answer changes on the same human timescale as docker's.
    return ("docker" in command and ("version" in command or "inspect" in command)
            or (bool(command) and command[0] == "pg_isready"))


def _run(command: list[str], timeout: float) -> tuple[int, str]:
    """One subprocess, like ``doctor._run`` (exit code, stdout + stderr)."""
    import subprocess

    cache_key = tuple(command) if _is_docker_probe(command) else None
    if cache_key is not None:
        hit = _DOCKER_PROBE_CACHE.get(cache_key)
        if hit is not None and time.monotonic() - hit[0] < _DOCKER_PROBE_TTL_SECONDS:
            return hit[1]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        result = (done.returncode, (done.stdout or "") + (done.stderr or ""))
    except (OSError, subprocess.TimeoutExpired) as exc:
        result = (127, str(exc))
    if cache_key is not None:
        _DOCKER_PROBE_CACHE[cache_key] = (time.monotonic(), result)
    return result


# ------------------------------------------------------------------ postgres uptime
_PG_UPTIME_SQL = ("SELECT pg_postmaster_start_time(), "
                  "extract(epoch from (now() - pg_postmaster_start_time()))")
_PG_CONNECT_TIMEOUT = 2.0
# Pooled candidate engines for _pg_uptime_probe, keyed by rendered URL
# (in-memory only; see attempt_url). Bounded by the candidate list (<=3).
_PG_CANDIDATE_ENGINES: dict[str, Any] = {}


def _pg_sanitize(text: str, secrets: Iterable[str]) -> str:
    """An error string safe to show: candidate passwords stripped, one line, short."""
    out = " ".join(str(text).split())
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out[:200]


def _pg_query(engine: Any, target: str, secrets: Iterable[str]) -> PgProbe:
    """Run the uptime query on one engine; never raises."""
    from sqlalchemy import text

    start = time.perf_counter()
    try:
        with engine.connect() as conn:
            row = conn.execute(text(_PG_UPTIME_SQL)).one()
    except Exception as exc:
        return PgProbe(ok=False, target=target,
                       error=_pg_sanitize(f"{type(exc).__name__}: {exc}", secrets))
    latency = round((time.perf_counter() - start) * 1000, 1)
    started, uptime = row[0], row[1]
    if isinstance(uptime, Decimal):        # extract(epoch ...) is numeric -> Decimal
        uptime = float(uptime)
    if (isinstance(uptime, bool) or not isinstance(uptime, (int, float))
            or uptime != uptime or uptime in (float("inf"), float("-inf")) or uptime < 0):
        return PgProbe(ok=False, target=target, latency_ms=latency,
                       error="thời gian khởi động của Postgres trả giá trị không dùng được")
    started_iso = started.isoformat() if hasattr(started, "isoformat") else str(started)
    return PgProbe(ok=True, uptime_seconds=float(uptime), started_at=started_iso,
                   latency_ms=latency, target=target)


def _env_port(*names: str, default: int = 5432) -> int:
    import os

    for name in names:
        raw = os.environ.get(name)
        if raw:
            try:
                port = int(raw)
            except ValueError:
                continue
            if 0 < port < 65536:
                return port
    return default


def _pg_uptime_probe(ctx: Any) -> PgProbe:
    """Real Postgres uptime: ``now() - pg_postmaster_start_time()`` over a real
    connection, first candidate that answers wins.

    Candidates, in order (deduplicated by host/port/db/user): the web store's
    own engine when it is Postgres (the stack deployment's ``KITE_WEB_DB``);
    ``KITE_WEB_DB`` from the environment; libpq ``PGHOST``/``PGPORT``/
    ``PGUSER``/``PGDATABASE``/``PGPASSWORD`` when ``PGHOST`` is set; loopback
    ``127.0.0.1`` (port ``KITE_PG_PORT``/``PGPORT``/5432, user
    ``PGUSER``/``postgres``, db ``PGDATABASE``/``postgres`` — the stack
    publishes Postgres on loopback, ``deploy/stack/compose.yaml``). Each new
    connection gets a 2 s connect timeout. Passwords only ever travel inside
    the connection URL; the result carries ``host:port/db`` and sanitized
    errors, never credentials. When every candidate fails the caller falls
    back to the old ``pg_isready`` behaviour.
    """
    import os

    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL, make_url

    tried: set[tuple[str, int, str, str]] = set()
    failures: list[str] = []

    def attempt(engine: Any, key: tuple[str, int, str, str], target: str,
                secrets: list[str]) -> PgProbe | None:
        if key in tried:
            return None
        tried.add(key)
        result = _pg_query(engine, target, secrets)
        if result.ok:
            return result
        failures.append(f"{target}: {result.error}")
        return None

    # 1. The web store's own engine (no new credentials, no new connection pool).
    engine = getattr(getattr(ctx, "store", None), "engine", None)
    if engine is not None and getattr(getattr(engine, "dialect", None), "name", "") == "postgresql":
        url = engine.url
        target = f"{url.host or 'socket'}:{url.port or 5432}/{url.database or ''}"
        hit = attempt(engine, (url.host or "", url.port or 5432, url.database or "",
                               url.username or ""), target,
                      [url.password or "", os.environ.get("PGPASSWORD", "")])
        if hit is not None:
            return hit

    def attempt_url(url: Any) -> PgProbe | None:
        if url.drivername == "postgresql":
            url = url.set(drivername="postgresql+psycopg")
        target = f"{url.host or 'socket'}:{url.port or 5432}/{url.database or ''}"
        key = (url.host or "", url.port or 5432, url.database or "", url.username or "")
        if key in tried:
            return None
        connect_args = ({"connect_timeout": int(_PG_CONNECT_TIMEOUT)}
                        if url.drivername.endswith("+psycopg") else {})
        # Việc 8: a NullPool candidate paid a full TCP + SCRAM auth handshake
        # on every poll (measured 200–900ms of the monitor-page payload under
        # load, dominating it). Candidate engines are pooled per URL instead:
        # the probe still runs the real uptime query over a real connection
        # and its latency is still measured per call — only the handshake is
        # amortized. pool_pre_ping replaces a connection Postgres dropped
        # (restart) transparently; a failed probe evicts the engine so the
        # next poll rebuilds it. The cache key holds the URL (with its
        # password) in process memory only — never logged, never returned.
        cache_key = url.render_as_string(hide_password=False)
        candidate = _PG_CANDIDATE_ENGINES.get(cache_key)
        if candidate is None:
            try:
                candidate = create_engine(
                    url, connect_args=connect_args, pool_size=1, max_overflow=0,
                    pool_pre_ping=True, pool_recycle=300, pool_timeout=2)
            except Exception as exc:        # a malformed candidate must not take the page down
                tried.add(key)
                failures.append(f"{target}: "
                                + _pg_sanitize(f"{type(exc).__name__}: {exc}",
                                               [url.password or "",
                                                os.environ.get("PGPASSWORD", "")]))
                return None
            _PG_CANDIDATE_ENGINES[cache_key] = candidate
        hit = attempt(candidate, key, target,
                      [url.password or "", os.environ.get("PGPASSWORD", "")])
        if hit is None:
            _PG_CANDIDATE_ENGINES.pop(cache_key, None)
            candidate.dispose()
        return hit

    # 2. KITE_WEB_DB (the URL `kite web serve --db` was given, cli.py).
    web_db = os.environ.get("KITE_WEB_DB")
    if web_db:
        try:
            parsed = make_url(web_db)
        except Exception:
            parsed = None
        if parsed is not None and parsed.drivername.startswith("postgresql"):
            hit = attempt_url(parsed)
            if hit is not None:
                return hit

    # 3. libpq environment, when the deployment sets it.
    pghost = os.environ.get("PGHOST")
    if pghost:
        hit = attempt_url(URL.create(
            "postgresql+psycopg", username=os.environ.get("PGUSER") or "postgres",
            password=os.environ.get("PGPASSWORD") or None, host=pghost,
            port=_env_port("PGPORT"), database=os.environ.get("PGDATABASE") or "postgres"))
        if hit is not None:
            return hit

    # 4. Loopback (stack deployment + local dev Postgres).
    hit = attempt_url(URL.create(
        "postgresql+psycopg", username=os.environ.get("PGUSER") or "postgres",
        password=os.environ.get("PGPASSWORD") or None, host="127.0.0.1",
        port=_env_port("KITE_PG_PORT", "PGPORT"),
        database=os.environ.get("PGDATABASE") or "postgres"))
    if hit is not None:
        return hit

    return PgProbe(ok=False, error="; ".join(failures)[:300] or "không có đầu mối kết nối Postgres")


# Việc 8: a failing pg_uptime re-tries every candidate connection on every
# monitor-page poll (measured ~100ms of refused connections, then the
# pg_isready fallback spawn). Cache the failure for 30s — a Postgres that
# comes back (or credentials that get fixed) shows within one window, the
# same bargain as the docker probe cache. Successes are never cached: the
# uptime and latency the page shows stay freshly measured.
_PG_FAILURE_TTL_SECONDS = 30.0
_PG_FAILURE_CACHE: tuple[float, PgProbe] | None = None


def _pg_uptime_probe_cached(ctx: Any) -> PgProbe:
    global _PG_FAILURE_CACHE
    hit = _PG_FAILURE_CACHE
    if hit is not None and time.monotonic() - hit[0] < _PG_FAILURE_TTL_SECONDS:
        return hit[1]
    result = _pg_uptime_probe(ctx)
    _PG_FAILURE_CACHE = None if result.ok else (time.monotonic(), result)
    return result


# ------------------------------------------------------------------ helpers
def _service(service_id: str, status: str, *, latency_ms: float | None = None,
             uptime_ms: float | None = None, uptime_note: str | None = None,
             last_error: dict | None = None, detail: str = "",
             source: str = "", uptime_reason: str = "") -> dict[str, Any]:
    """One service row. ``uptime_ms`` is a real number only where a probe measured
    it (Postgres); elsewhere ``None`` with the honest-gap ``uptime_note``."""
    return {"id": service_id, "label": SERVICE_LABELS[service_id], "status": status,
            "latency_ms": latency_ms, "uptime_ms": uptime_ms,
            "uptime_note": (uptime_note if uptime_note is not None
                            else UPTIME_NOTE.format(reason=uptime_reason)),
            "last_error": last_error, "detail": detail, "source": source}


def _latest_gateway_errors(records: list[dict]) -> tuple[dict | None, dict[str, dict]]:
    """(newest failed gateway request overall, newest per worker) in one pass.

    Same records ``journal.show_task`` reads for its ``errors`` list; ``at``/``error``
    are the journal's own fields, nothing is invented when there is no failure.
    Việc 8: the payload used to re-read the whole gateway journal once for the
    gateway row and once per worker group member."""
    latest: dict | None = None
    by_worker: dict[str, dict] = {}
    for record in records:
        if record.get("outcome") == "ok" or not record.get("error"):
            continue
        entry = {"at": record.get("at"), "message": str(record.get("error"))[:300]}
        latest = entry
        worker = record.get("worker")
        if isinstance(worker, str):
            by_worker[worker] = entry
    return latest, by_worker


def _latest_gateway_error(journal: Any, worker_id: str | None = None) -> dict | None:
    """The newest failed gateway request (``outcome != "ok"``), optionally one worker's."""
    latest, by_worker = _latest_gateway_errors(journal.read("gateway"))
    return latest if worker_id is None else by_worker.get(worker_id)


def _latest_launch_failures(records: list[dict]) -> dict[str, dict]:
    """Newest failed Kaggle launch per worker, from ``journal.launch_summary``."""
    from ..journal import launch_summary

    by_worker: dict[str, dict] = {}
    for failure in launch_summary(records).get("recent_failures") or []:
        worker = failure.get("worker")
        if isinstance(worker, str):
            by_worker[worker] = {"at": failure.get("at"),
                                 "message": str(failure.get("error") or "")[:300]}
    return by_worker


def _latest_launch_failure(journal: Any, worker_id: str | None = None) -> dict | None:
    """The newest failed Kaggle launch, from ``journal.launch_summary`` (``"launches"``)."""
    from ..journal import launch_summary

    failures = launch_summary(journal.read("launches")).get("recent_failures") or []
    latest = None
    for failure in failures:
        if worker_id is not None and failure.get("worker") != worker_id:
            continue
        latest = {"at": failure.get("at"), "message": str(failure.get("error") or "")[:300]}
    return latest


def _rule_statuses(rules: list[dict], values: dict[str, dict[str, float]]) -> list[dict]:
    """Each rule with its current value and whether it is over its threshold.

    Pure reporting — unlike ``evaluate_and_notify`` this never fires, never writes
    history and never sends ntfy; the "check now" endpoint owns firing.
    """
    from .monitor_alerts import METRIC_LABELS

    out = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        value = (values.get(str(rule.get("worker_id"))) or {}).get(str(rule.get("metric")))
        # Defense in depth behind load_state's cleaning: a threshold that
        # is not a finite number reports as null and never counts as over
        # (float("abc")/float([...]) here used to 400/500 the whole page,
        # and NaN/Infinity serialized as invalid JSON tokens — A8).
        threshold = rule.get("threshold")
        threshold = (float(threshold) if isinstance(threshold, (int, float))
                     and not isinstance(threshold, bool)
                     and threshold == threshold
                     and threshold not in (float("inf"), float("-inf")) else None)
        value = (float(value) if isinstance(value, (int, float))
                 and not isinstance(value, bool)
                 and value == value and value not in (float("inf"), float("-inf")) else None)
        out.append({"id": rule.get("id"), "worker_id": rule.get("worker_id"),
                    "metric": rule.get("metric"),
                    "metric_label": METRIC_LABELS.get(str(rule.get("metric")),
                                                      str(rule.get("metric"))),
                    "threshold": threshold, "enabled": bool(rule.get("enabled", True)),
                    "value": value,
                    "over": value is not None and threshold is not None and value >= threshold,
                    "source": "alerts.json"})
    return out


# ------------------------------------------------------------------ payload
def _monitor_journal_bundle(ctx: Any) -> dict[str, Any]:
    """The journal + alert-state reads behind the payload, synchronous (thread).

    Việc 8: one gateway-journal read and one launches read serve the gateway
    row and every worker group's ``last_error`` (the sequential payload
    re-read both files per group member, on the event loop)."""
    from .monitor_alerts import load_state

    journal = ctx.journal()
    gw_latest, gw_by_worker = _latest_gateway_errors(journal.read("gateway"))
    return {"gw_latest": gw_latest, "gw_by_worker": gw_by_worker,
            "launch_by_worker": _latest_launch_failures(journal.read("launches")),
            "alert_state": load_state(ctx.state_dir)}


def _apply_monitor_store(ctx: Any, services: list[dict[str, Any]],
                         values: dict[str, dict[str, float]]) -> tuple[list[dict], list[dict]]:
    """monitor_store (SQLite): health history, stored thresholds, stored alert
    history. The store is where thresholds/alerts are KEPT; the engine above is
    what FIRES. Reading the store never changes a live probe result and never
    fires a rule: past probes only enrich ``uptime_note`` (and fill a missing
    ``latency_ms`` from the last stored probe, marked as stored), stored
    thresholds are reported alongside the engine rules, and this round's live
    probe results are recorded for the next read. Any store error fails closed
    to the pre-store behaviour (live probes + alerts.json only). With an empty
    store the payload is byte-identical to before (the tests pin this).

    Synchronous — the payload awaits it in a thread (Việc 8: the SQLite reads
    and per-service health writes used to run on the event loop)."""
    store_rules: list[dict] = []
    store_history: list[dict] = []
    try:
        from .monitor_alerts import METRIC_LABELS as _STORE_METRIC_LABELS
        from .monitor_store import breached, monitor_store_for

        # Shared store (schema DDL once per process, not per poll) and one
        # aggregate query for every service's summary (Việc 8).
        store = monitor_store_for(ctx.state_dir)
        summaries = store.health_summaries()
        latest = {row["service"]: row for row in store.latest_health()}
        live_latency = {s["id"]: s["latency_ms"] for s in services}
        for service in services:
            summary = summaries.get(service["id"]) or {}
            checks = summary.get("checks") or 0
            if checks:
                uptime = summary.get("uptime_pct")
                last_at = iso(summary["last_ts"]) if summary.get("last_ts") else "?"
                if service["uptime_ms"] is not None:
                    # A measured continuous uptime (Postgres) stays first;
                    # the stored probe ratio is appended, not substituted.
                    note = (f"{service['uptime_note']} Lịch sử đo trong "
                            f"monitor.sqlite3: uptime {uptime}% "
                            f"({checks} lần đo, gần nhất {last_at}).")
                else:
                    note = (f"lịch sử đo trong monitor.sqlite3: uptime {uptime}% "
                            f"({checks} lần đo, gần nhất {last_at}) — thời gian chạy liên tục "
                            "không đo được, chỉ tỉ lệ lần đo đạt.")
                stored_latency = (latest.get(service["id"]) or {}).get("latency_ms")
                # A stored latency belongs to a probe that ANSWERED. Filling it
                # in for a DOWN service paints a dead node with a live-looking
                # response time (Pha 3 vòng 3, measured on the fresh deploy:
                # gateway down with latency_ms=284 from an earlier round; the
                # FE shows the number bare, the "stored" marking lives only in
                # uptime_note which the page never renders). Down keeps null —
                # the page shows "—", which is the truth for a probe that did
                # not answer this round.
                if (service["status"] != DOWN and service["latency_ms"] is None
                        and isinstance(stored_latency, (int, float))
                        and not isinstance(stored_latency, bool)
                        and stored_latency == stored_latency
                        and stored_latency not in (float("inf"), float("-inf"))
                        and stored_latency >= 0):
                    service["latency_ms"] = stored_latency
                    note += (f" Phản hồi {stored_latency} ms là lần đo gần nhất đã lưu, "
                             "không phải lần đo này.")
                service["uptime_note"] = note
        # Record this round's live probes (only probes that really answered:
        # unknown/not_configured means "no probe", not a failure — recording it
        # as failed would poison the stored uptime). One transaction for
        # the round (Việc 8: per-service commits cost ~22 fsyncs a poll).
        try:
            store.record_health_many([
                {"service": service["id"], "ok": service["status"] == OK,
                 "latency_ms": live_latency.get(service["id"]),
                 "status": "ok" if service["status"] == OK else "lỗi",
                 "detail": service["detail"]}
                for service in services if service["status"] in (OK, DOWN)])
        except Exception:
            pass
        # Stored thresholds (worker + service scope) as report-only rules.
        service_by_id = {s["id"]: s for s in services}

        def _finite_or_none(number: Any) -> float | None:
            return (float(number) if isinstance(number, (int, float))
                    and not isinstance(number, bool) and number == number
                    and number not in (float("inf"), float("-inf")) else None)

        for row in store.list_thresholds():
            # A hand-edited DB row with a non-finite threshold cannot be
            # reported honestly (it would serialize as an invalid JSON
            # token); skip it like breached() already refuses to trip on it.
            if _finite_or_none(row.get("threshold")) is None:
                continue
            scope, target, metric = row["scope"], row["target"], row["metric"]
            if scope == "worker":
                value = (values.get(target) or {}).get(metric)
            else:
                svc = service_by_id.get(target)
                if svc is None:
                    value = None
                elif metric == "latency_ms":
                    value = svc.get("latency_ms")
                elif metric == "uptime_pct":
                    value = (summaries.get(target) or {}).get("uptime_pct")
                elif metric == "ok":
                    value = (1.0 if svc["status"] == OK else
                             0.0 if svc["status"] == DOWN else None)
                else:
                    value = None
            store_rules.append({
                "id": f"store:{scope}:{target}:{metric}",
                "worker_id": target if scope == "worker" else None,
                "service": target if scope == "service" else None,
                "metric": metric,
                "metric_label": _STORE_METRIC_LABELS.get(metric, metric),
                "threshold": _finite_or_none(row.get("threshold")),
                "enabled": bool(row["enabled"]),
                "value": _finite_or_none(value), "over": breached(row, value),
                "source": "store", "formula": row.get("formula") or ""})
        for row in store.alert_history(limit=200):
            store_history.append({
                "at": row["at"], "worker_id": row.get("worker_id"),
                "service": row.get("service"), "metric": row["metric"],
                "value": _finite_or_none(row.get("value")),
                "threshold": _finite_or_none(row.get("threshold")),
                "message": row["message"], "level": row["level"],
                "notified": False, "source": "store"})
    except Exception:
        store_rules = []
        store_history = []
    return store_rules, store_history


def _folded_system_limits(ctx: Any, config: Any) -> dict[str, Any] | None:
    """The system-wide cost limits folded into this payload (``limits``):
    exactly the ``system`` + ``progress`` blocks ``GET /api/settings/limits``
    returns (``web/system_limits.py: system_limits_view`` — one computation,
    two carriers), so the Giám sát page reads its cost-table thresholds
    from the payload it already polls instead of fetching the limits
    endpoint separately (V4-8b: the page's initial endpoint set must not
    grow). Synchronous (file + ledger + journal reads) — the payload awaits
    it in a thread like the other synchronous reads.

    Degrade, never 500: a corrupt limits file already reads as the defaults
    with ``corrupt == true`` inside the view (the settings endpoint's
    behaviour); any unexpected failure here returns ``None`` and the FE
    derives the system threshold exactly as it did when its separate
    limits fetch failed ("—" / no threshold set). Non-finite numbers are
    sanitized to ``None`` (``finite_json``, A8) so the payload never
    carries an invalid JSON token."""
    try:
        from .monitor import finite_json
        from .system_limits import system_limits_view

        return finite_json(system_limits_view(ctx, config))
    except Exception:
        return None


async def build_monitor_page_payload(ctx: Any, probes: Probes | None = None) -> dict[str, Any]:
    """The GET /api/monitor-page response (no alert evaluation, no ntfy send).

    One deliberate write: this round's live probe results are recorded into
    ``monitor_store`` health history for the next read (unknown/not_configured
    probes are not recorded — "no probe" is not a failure).

    Việc 8: the independent live probes (gateway, web store, Temporal TCP,
    Postgres, Docker, browser presence, knowledge documents, GPU quota) and
    the journal reads run concurrently instead of one after another, and the
    synchronous journal/store work runs in threads — the payload's wall time
    is the slowest single probe, not their sum. The Postgres pg_isready
    fallback stays behind its real-connection probe (it only runs when that
    fails), and the cost computation starts as soon as the gateway status it
    reuses is known. Service order, texts and latencies are unchanged."""
    from .monitor import _month_start_utc, _workers_and_values, finite_json

    probes = probes or Probes()
    config = ctx.config()
    now = ctx.clock()

    # ---- gateway (timed; the worker services + costs reuse its status).
    # One retry before concluding down (V6-7b): the web's gateway GET
    # timeout is 3s (cli._gateway_timeout_seconds, fail-fast by design),
    # and under heavy VM load /status answered in 3.5s — a single timed-out
    # round painted the Gateway node red for one poll although the gateway
    # was alive (V6-7 measured it live). A transient timeout is not a dead
    # gateway: retry once, report the successful call's latency, and only
    # call it down when both attempts fail (the error says so).
    async def gateway_probe() -> tuple[dict | None, str | None, float | None]:
        error: str | None = None
        for attempt in range(2):
            gw_start = time.perf_counter()
            try:
                status = await ctx.gateway("GET", "/status", None)
            except Exception as exc:                              # gateway down, like monitor.py
                error = str(exc)[:300]
                continue
            if not isinstance(status, dict):
                # A 200 with a garbled body is not a healthy gateway: the
                # payload builder subscripts the status, so accepting it
                # here turned /api/monitor-page into a 500 (U5 Pha 4).
                error = "gateway /status trả dữ liệu không phải dict trạng thái"
                continue
            return status, None, round((time.perf_counter() - gw_start) * 1000, 1)
        return None, f"{error} (đã thử lại 1 lần, vẫn lỗi)", None

    # ---- web (itself: a real round-trip through its own store)
    async def web_probe() -> dict[str, Any]:
        try:
            web_start = time.perf_counter()
            users = await asyncio.to_thread(probes.user_count, ctx.store)
            return _service(
                "web", OK, latency_ms=round((time.perf_counter() - web_start) * 1000, 1),
                detail=f"đang phục vụ request này; store đọc được ({users} tài khoản)",
                source="Store.user_count() trong tiến trình web",
                uptime_reason="web không ghi thời gian khởi động")
        except Exception as exc:
            return _service(
                "web", DOWN, last_error={"at": iso(now), "message": str(exc)[:300]},
                detail="không đọc được store của web",
                source="Store.user_count() trong tiến trình web",
                uptime_reason="web không ghi thời gian khởi động")

    # ---- temporal (TCP, like doctor.py)
    async def temporal_probe() -> dict[str, Any]:
        from ..doctor import _host_port

        host, port = _host_port(config.temporal_endpoint, 7233)
        connected, t_latency = await asyncio.to_thread(probes.tcp, host, port, 3.0)
        return _service(
            "temporal", OK if connected else DOWN, latency_ms=t_latency,
            last_error=None if connected else {"at": iso(now),
                                               "message": f"không kết nối được {host}:{port}"},
            detail=f"{host}:{port} nhận kết nối" if connected else f"không kết nối được {host}:{port}",
            source="TCP tới config.temporal_endpoint (doctor._host_port)",
            uptime_reason="đầu đo TCP không trả thời gian chạy")

    # ---- postgres: a real connection first (``_pg_uptime_probe`` reads
    # ``now() - pg_postmaster_start_time()`` — the only real uptime source).
    # Only when no candidate connection answers does the old pg_isready check
    # run (the check deploy/compose.yaml uses; a bare TCP connect is not a
    # Postgres check — on this VM "postgres" resolves to an unrelated host
    # with an open 5432 that does not answer pg_isready). Outside a Compose
    # deployment a failed probe is "unknown", never "down"; inside one it is
    # Kite's own DB.
    async def postgres_probe() -> dict[str, Any]:
        from .. import stack as _stack

        pg_probe = await asyncio.to_thread(probes.pg_uptime, ctx)
        if pg_probe.ok and pg_probe.uptime_seconds is not None:
            return _service(
                "postgres", OK, latency_ms=pg_probe.latency_ms,
                uptime_ms=round(pg_probe.uptime_seconds * 1000, 1),
                uptime_note=(f"thời gian chạy thật: {pg_probe.uptime_seconds:.1f} giây "
                             f"(Postgres khởi động lúc {pg_probe.started_at})"),
                detail=(f"Postgres nhận kết nối tại {pg_probe.target} và trả "
                        "thời gian khởi động"),
                source="truy vấn thời gian khởi động qua kết nối Postgres thật")
        pg_start = time.perf_counter()
        pg_code, pg_output = await asyncio.to_thread(
            probes.run, ["pg_isready", "-h", "postgres", "-p", "5432", "-t", "2"], 10.0)
        pg_latency = round((time.perf_counter() - pg_start) * 1000, 1)
        pg_in_compose = _stack.in_compose()
        if pg_code == 0:
            return _service(
                "postgres", OK, latency_ms=pg_latency,
                detail=("Postgres nhận kết nối (kiểm tra sẵn sàng); truy vấn "
                        "thời gian khởi động qua kết nối Postgres không thành công: "
                        + pg_probe.error),
                source="kiểm tra sẵn sàng của Postgres trong mạng nội bộ bản triển khai",
                uptime_reason=("kiểm tra sẵn sàng không trả thời gian chạy và truy vấn "
                               "thời gian khởi động qua kết nối Postgres "
                               "không thành công"))
        return _service(
            "postgres", DOWN if pg_in_compose else UNKNOWN, latency_ms=pg_latency,
            # The probe failure IS the node's last error even when the
            # verdict stays UNKNOWN (outside Compose the web cannot tell a
            # dead Postgres from an unreachable one) — without it the
            # detail card showed "Không có" under a non-healthy badge.
            last_error={"at": iso(now), "message": pg_probe.error[:300]},
            detail=("không kết nối được Postgres từ web: truy vấn "
                    "thời gian khởi động thất bại (" + pg_probe.error + "); "
                    "kiểm tra sẵn sàng của Postgres không trả lời "
                    "(không tới được máy chủ Postgres)")
                   + (" — đây là Postgres của Kite trong mạng nội bộ của bản triển khai này"
                      if pg_in_compose else
                      " — Postgres của Kite nằm trong mạng nội bộ của bản triển khai "
                      "hoặc ở 127.0.0.1 trong stack; "
                      "không tới được từ đây không có nghĩa là Postgres chết"),
            source=("truy vấn thời gian khởi động qua kết nối Postgres thật; "
                    "dự phòng bằng kiểm tra sẵn sàng của Postgres"),
            uptime_reason=("không kết nối được Postgres để truy vấn "
                           "thời gian khởi động"))

    # ---- sandbox docker (doctor.py's compose guard + docker version check)
    async def sandbox_probe() -> dict[str, Any]:
        sandbox = getattr(config, "sandbox", None)
        if sandbox is None:
            return _service(
                "sandbox", NOT_CONFIGURED, detail="không cấu hình sandbox trong config",
                source="config.sandbox", uptime_reason="không có sandbox để đo")
        from .. import stack

        if stack.in_compose() and not Path("/var/run/docker.sock").exists():
            return _service(
                "sandbox", UNKNOWN,
                detail="chỉ container worker dùng Docker (triển khai Compose)",
                source="doctor.py: stack.in_compose() + /var/run/docker.sock",
                uptime_reason="docker version không trả thời gian chạy")
        docker = list(sandbox.docker_command)
        # version + image + network inspects are independent subprocesses:
        # together, not one after another (image/network results are only
        # read when version answers). Doctor FAILs a missing image and a
        # non-internal network, so the node is DOWN for both too (V6-9) —
        # a green node whose detail admits "chưa có" would claim a sandbox
        # that cannot run.
        (code, output), (img_code, img_output), (net_code, net_output) = await asyncio.gather(
            asyncio.to_thread(probes.run,
                              [*docker, "version", "--format", "{{.Server.Version}}"], 20.0),
            asyncio.to_thread(probes.run,
                              [*docker, "image", "inspect", "-f", "{{.Id}}", sandbox.image], 20.0),
            asyncio.to_thread(probes.run,
                              [*docker, "network", "inspect", "-f", "{{.Internal}}",
                               sandbox.network], 20.0))
        if code != 0:
            # Luật UI 6: output thô của CLI docker không lên web (có thể chứa
            # đường dẫn socket/chi tiết máy) — chi tiết nằm ở nhật ký máy.
            logging.getLogger(__name__).warning("docker version failed: %s", output.strip()[-300:])
            return _service(
                "sandbox", DOWN,
                last_error={"at": iso(now), "message": "không chạy được docker trên máy Kite"},
                detail="không chạy được docker trên máy Kite",
                source="kiểm tra docker trên máy Kite",
                uptime_reason="docker không trả thời gian chạy")
        if img_code != 0:
            logging.getLogger(__name__).warning("docker image inspect failed: %s", img_output.strip()[-300:])
            return _service(
                "sandbox", DOWN,
                last_error={"at": iso(now),
                            "message": f"không thấy image {sandbox.image} trên máy Kite"},
                detail=(f"docker server {output.strip()}; image {sandbox.image} chưa có "
                        "(cần dựng lại sandbox trên máy Kite) — sandbox không chạy được"),
                source="kiểm tra docker + image sandbox trên máy Kite",
                uptime_reason="docker không trả thời gian chạy")
        if not (net_code == 0 and net_output.strip() == "true"):
            logging.getLogger(__name__).warning("docker network inspect failed: %s", net_output.strip()[-300:])
            return _service(
                "sandbox", DOWN,
                last_error={"at": iso(now),
                            "message": f"mạng {sandbox.network} không internal"},
                detail=(f"docker server {output.strip()}; image {sandbox.image} có sẵn; "
                        f"mạng {sandbox.network} không internal (sandbox tới được Internet) "
                        "— sandbox không chạy được"),
                source="kiểm tra docker + mạng sandbox trên máy Kite",
                uptime_reason="docker không trả thời gian chạy")
        return _service(
            "sandbox", OK,
            detail=f"docker server {output.strip()}; image {sandbox.image} có sẵn; "
                   f"mạng {sandbox.network} internal (không Internet)",
            source="kiểm tra docker + image/mạng sandbox trên máy Kite",
            uptime_reason="docker không trả thời gian chạy")

    # ---- kaggle browser (presence + the live session, both measured).
    # Truth rule (V6-7, refining V6-9's gating): a present browser is OK
    # even when no worker uses it yet (the owner can still open the Browser
    # page and press Save Version by hand — capability is the current
    # truth); a MISSING browser is DOWN only when an enabled Kaggle worker
    # actually launches via browser (doctor gates its check the same way),
    # otherwise NOT_CONFIGURED — red-alarming a missing Chromium nobody
    # uses would state a failure that blocks nothing. The session half is
    # measured too (V6-7b): the gateway's KiteBrowser answers
    # ``GET /kite/browser/status`` (open/background/url/error), so the
    # detail states the session's real state instead of claiming no data
    # exists; a session that errored without opening is DOWN.
    async def _browser_session() -> dict[str, Any] | None:
        try:
            if probes.browser_status is not None:
                status = probes.browser_status(ctx)
                if inspect.isawaitable(status):
                    status = await status
            else:
                status = await ctx.gateway("GET", "/kite/browser/status", None)
        except Exception:
            return None
        return status if isinstance(status, dict) and "open" in status else None

    def _session_text(session: dict[str, Any] | None) -> str:
        if session is None:
            return "không hỏi được gateway về phiên trình duyệt đang chạy"
        if session.get("open"):
            where = "chạy nền" if session.get("background") else "đang mở"
            url = str(session.get("url") or "").strip()
            return f"phiên trình duyệt {where}" + (f" tại {url}" if url else "")
        return "phiên trình duyệt chưa mở"

    async def browser_probe() -> dict[str, Any]:
        missing, session = await asyncio.gather(
            asyncio.to_thread(probes.browser_missing), _browser_session())
        session_text = _session_text(session)
        if not missing:
            error = str((session or {}).get("error") or "").strip()
            if session is not None and error and not session.get("open"):
                return _service(
                    "kaggle_browser", DOWN,
                    last_error={"at": iso(now), "message": error[:300]},
                    detail=f"có Playwright và Chromium nhưng phiên trình duyệt lỗi: {error[:200]}",
                    source="doctor.browser_missing() + gateway /kite/browser/status",
                    uptime_reason="không có đầu đo thời gian chạy của phiên trình duyệt")
            return _service(
                "kaggle_browser", OK,
                detail=f"có Playwright và Chromium — {session_text}",
                source="doctor.browser_missing() + gateway /kite/browser/status",
                uptime_reason="không có đầu đo thời gian chạy của phiên trình duyệt")
        browser_workers = [p.effective_worker_id for p in config.providers
                           if p.enabled and p.adapter == "pull" and p.launch is not None
                           and p.launch.via == "browser"]
        if not browser_workers:
            return _service(
                "kaggle_browser", NOT_CONFIGURED,
                detail=(f"không có worker Kaggle nào đặt launch.via browser — trình duyệt Kite "
                        f"chưa được dùng (khi cần dùng sẽ thiếu {missing})"),
                source="config.providers (launch.via) + doctor.browser_missing()",
                uptime_reason="không có đầu đo thời gian chạy của phiên trình duyệt")
        return _service(
            "kaggle_browser", DOWN,
            last_error={"at": iso(now), "message": f"thiếu {missing}"},
            detail=(f"thiếu {missing} — worker {', '.join(browser_workers)} đặt launch.via browser "
                    f"nên không tự bật được notebook; {session_text}"),
            source="doctor.browser_missing() + gateway /kite/browser/status",
            uptime_reason="không có đầu đo thời gian chạy của phiên trình duyệt")

    # ---- knowledge store (a real read of the on-disk documents)
    async def knowledge_probe() -> dict[str, Any]:
        try:
            docs = await asyncio.to_thread(probes.list_documents, ctx.state_dir)
            return _service(
                "knowledge", OK,
                detail=f"{len(docs)} tài liệu trong kho",
                source="knowledge.list_documents(state_dir)",
                uptime_reason="kho tài liệu là file trên đĩa, không có tiến trình để đo thời gian chạy")
        except Exception as exc:
            return _service(
                "knowledge", DOWN, last_error={"at": iso(now), "message": str(exc)[:300]},
                detail="không đọc được kho tài liệu",
                source="knowledge.list_documents(state_dir)",
                uptime_reason="kho tài liệu là file trên đĩa, không có tiến trình để đo thời gian chạy")

    async def quota_probe() -> dict | None:
        if ctx.quota is None:
            return None
        try:
            return await ctx.quota()
        except Exception:
            return None

    tasks = {
        "gateway": asyncio.create_task(gateway_probe()),
        "web": asyncio.create_task(web_probe()),
        "temporal": asyncio.create_task(temporal_probe()),
        "postgres": asyncio.create_task(postgres_probe()),
        "sandbox": asyncio.create_task(sandbox_probe()),
        "browser": asyncio.create_task(browser_probe()),
        "knowledge": asyncio.create_task(knowledge_probe()),
        "quota": asyncio.create_task(quota_probe()),
        "journal": asyncio.create_task(asyncio.to_thread(_monitor_journal_bundle, ctx)),
        # Folded system limits (file + ledger + journal reads, thread):
        # independent of the gateway status, so it runs with the probes;
        # _folded_system_limits never raises (degrades to None).
        "limits": asyncio.create_task(asyncio.to_thread(_folded_system_limits, ctx, config)),
    }
    gateway_status, gateway_error, gw_latency = await tasks["gateway"]

    # ---- costs + thresholds + alerts (Gói 8, reused — no re-evaluation here)
    # Starts as soon as the gateway status it reuses is known, while the
    # slower probes (Docker, Postgres) are still running; the whole
    # computation (ledger construction reads the journal) runs in a thread.
    workers_task = asyncio.create_task(asyncio.to_thread(
        lambda: _workers_and_values(config, ctx.ledger(), ctx.journal(), now,
                                    _month_start_utc(now), gateway_status)))

    results = await asyncio.gather(
        tasks["web"], tasks["temporal"], tasks["postgres"], tasks["sandbox"],
        tasks["browser"], tasks["knowledge"], tasks["quota"], tasks["journal"],
        tasks["limits"], workers_task, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    (web_service, temporal_service, postgres_service, sandbox_service,
     browser_service, knowledge_service, gpu_quota, bundle,
     folded_limits, (workers, values)) = results
    alert_state = bundle["alert_state"]

    services: list[dict[str, Any]] = []
    # Only a list of dict rows is a worker list (U5 Pha 4): a garbled
    # ``workers`` value must not crash the payload builder on ``w.get``.
    _raw_gw_workers = (gateway_status or {}).get("workers")
    gw_workers = ([w for w in _raw_gw_workers if isinstance(w, dict)]
                  if isinstance(_raw_gw_workers, list) else [])
    gw_alive = sum(1 for w in gw_workers if w.get("alive"))
    # Workers the gateway still serves although config no longer enables
    # them (removed or switched off after the gateway loaded its config —
    # the gateway only reloads providers on restart). Counting them in
    # "N worker sống" while their group node said "không có worker nào
    # được cấu hình" made two nodes on one screen contradict each other
    # (V6-7b, fresh deploy: v1-7-test removed from config, gateway still
    # beating it). The gateway detail names them; the group nodes below
    # list them as gateway-held instead of denying they exist.
    enabled_ids = {p.effective_worker_id for p in config.providers if p.enabled}
    gw_held = [w for w in gw_workers if str(w.get("worker_id")) not in enabled_ids]
    if gateway_status is not None:
        held_note = ("; gateway còn giữ worker không còn bật trong config: "
                     + ", ".join(str(w.get("worker_id")) for w in gw_held)
                     + " — restart gateway để gỡ" if gw_held else "")
        def _count(value: Any) -> int:
            return (max(0, int(value)) if isinstance(value, (int, float))
                    and not isinstance(value, bool) and value == value
                    and value not in (float("inf"), float("-inf")) else 0)

        services.append(_service(
            "gateway", OK, latency_ms=gw_latency, last_error=bundle["gw_latest"],
            detail=f"chạy; {gw_alive}/{len(gw_workers)} worker sống, "
                   f"{_count(gateway_status.get('queued_jobs', 0))} request chờ, "
                   f"{_count(gateway_status.get('running_jobs', 0))} đang chạy{held_note}",
            source="gateway /status qua ctx.gateway",
            uptime_reason="gateway /status không trả thời gian khởi động"))
    else:
        services.append(_service(
            "gateway", DOWN, last_error={"at": iso(now), "message": gateway_error or "không gọi được gateway"},
            detail="không gọi được gateway /status",
            source="gateway /status qua ctx.gateway",
            uptime_reason="gateway /status không trả thời gian khởi động"))
    services.extend([web_service, temporal_service, postgres_service])

    # ---- workers: relay / runpod / kaggle, from the gateway status + config
    live = {str(w.get("worker_id")): w for w in gw_workers}
    for group, label in (("relay", "Worker Relay"), ("runpod", "Worker RunPod"),
                         ("kaggle", "Worker Kaggle")):
        def _group_of(p: Any) -> str:
            return ("kaggle" if p.adapter == "pull" else
                    "runpod" if p.relay is not None and p.relay.pod is not None
                    else "relay")

        configured = [p for p in config.providers if p.adapter in ("pull", "relay")
                      and _group_of(p) == group]
        members = [p for p in configured if p.enabled]
        # Gateway-held workers of this group (V6-7b): still served by the
        # gateway although config no longer enables them. A held worker
        # that is a disabled config member groups by its config; one
        # removed from config entirely groups by its gateway version
        # (relay workers beat as ``relay-<kind>``; pull workers carry
        # their code version — a removed RunPod pod beats as relay too,
        # but without config nothing distinguishes it, so it lands in
        # relay and the detail says the gateway holds it).
        configured_ids = {p.effective_worker_id for p in configured}
        all_config_ids = {p.effective_worker_id for p in config.providers}
        held = [w for w in gw_held
                if str(w.get("worker_id")) in configured_ids
                or (str(w.get("worker_id")) not in all_config_ids
                    and ("relay" if str(w.get("version") or "").startswith("relay-")
                         else "kaggle") == group)]
        held_alive = [w for w in held if w.get("alive")]

        def _held_part(w: dict) -> str:
            wid = str(w.get("worker_id"))
            state = "sống ở gateway" if w.get("alive") else "gateway còn giữ bản ghi cũ"
            beat = (f", heartbeat cách đây {w.get('seconds_since_heartbeat')}s"
                    if w.get("seconds_since_heartbeat") is not None else "")
            return (f"{wid}: {state}{beat} — không còn bật trong config, "
                    "restart gateway để gỡ")

        if not members and not held_alive:
            # Configured-but-disabled is a different truth from never
            # configured (V6-7): the old detail claimed "không có worker
            # nào được cấu hình" for a group whose workers exist but are
            # switched off.
            detail = (f"worker {label} đã cấu hình nhưng đang tắt: "
                      + ", ".join(p.effective_worker_id for p in configured)
                      if configured else
                      f"không có worker {label} nào được cấu hình")
            if held:
                detail += "; " + "; ".join(_held_part(w) for w in held)
            services.append(_service(
                group, NOT_CONFIGURED, detail=detail,
                source="config.providers", uptime_reason="không có worker để đo"))
            continue
        alive = [p for p in members if live.get(p.effective_worker_id, {}).get("alive")]
        parts = []
        for p in members:
            seen = live.get(p.effective_worker_id) or {}
            parts.append(f"{p.effective_worker_id}: "
                         + ("sống" if seen.get("alive") else "chưa kết nối")
                         + (f", đã nạp {seen.get('loaded_model')}" if seen.get("loaded_model") else "")
                         + (f", {seen.get('running', 0)} đang chạy" if seen.get("busy") else "")
                         + (f", heartbeat cách đây {seen.get('seconds_since_heartbeat')}s"
                            if seen.get("seconds_since_heartbeat") is not None else ""))
        parts.extend(_held_part(w) for w in held)
        last_error = None
        for p in members:
            last_error = (bundle["gw_by_worker"].get(p.effective_worker_id)
                          or bundle["launch_by_worker"].get(p.effective_worker_id)
                          or last_error)
        services.append(_service(
            group, OK if alive or held_alive else DOWN, last_error=last_error,
            detail="; ".join(parts), source="gateway /status + config.providers",
            uptime_reason="gateway /status không trả thời gian khởi động của worker"))

    services.extend([sandbox_service, browser_service, knowledge_service])

    # ---- ntfy (configured or not; never send a probe message)
    ntfy_ref = getattr(config, "notify", None).ntfy if getattr(config, "notify", None) is not None else None
    notified = [h for h in alert_state["history"] if isinstance(h, dict) and h.get("notified")]
    services.append(_service(
        "ntfy", OK if ntfy_ref else NOT_CONFIGURED,
        last_error=None,
        detail="đã cấu hình topic ntfy (lần gửi cảnh báo gần nhất: "
               f"{notified[-1].get('at') if notified else 'chưa gửi lần nào'})" if ntfy_ref
               else "chưa cấu hình ntfy (config.notify.ntfy trống): cảnh báo chỉ ghi vào lịch sử",
        source="config.notify.ntfy + monitor/alerts.json (history)",
        uptime_reason="ntfy là dịch vụ ngoài, web chỉ giữ URL topic"))

    store_rules, store_history = await asyncio.to_thread(
        _apply_monitor_store, ctx, services, values)

    rules = _rule_statuses(alert_state["rules"], values) + store_rules
    history = sorted([*alert_state["history"], *store_history],
                     key=lambda h: str(h.get("at") or ""))
    costs = {"workers": workers, "gpu_quota": finite_json(gpu_quota),
             "totals": {"today_usd": round(sum(w["spend"]["today_usd"] for w in workers), 4),
                        "month_usd": round(sum(w["spend"]["month_usd"] for w in workers), 4)}}

    return {"generated_at": iso(now),
            "services": services,
            "edges": [{"from": f, "to": t, "label": label, "evidence": evidence}
                      for f, t, label, evidence in EDGES],
            "costs": costs,
            # System-wide cost limits (system + progress, the settings
            # limits endpoint's blocks) for the cost table's system row;
            # None when the read failed unexpectedly (see
            # _folded_system_limits) — the page degrades, never 500s.
            "limits": folded_limits,
            "alerts": {"rules": rules, "history": history,
                       "active_count": sum(1 for r in rules if r["over"] and r["enabled"]),
                       "ntfy_configured": bool(ntfy_ref),
                       "latest_alert": history[-1] if history else None},
            "notes": ["uptime_ms chỉ có số thật ở Postgres (now() - pg_postmaster_start_time() "
                      "qua kết nối Postgres thật); các dịch vụ còn lại null vì chưa có nguồn "
                      "thời gian khởi động (xem uptime_note từng dịch vụ).",
                      "Không có chuỗi chi phí 14 ngày trong payload này."]}


def create_router(ctx: Any, auth: Any, audit: Any = None,
                  *, probes: Probes | None = None) -> APIRouter:
    """The Giám sát router (``audit`` accepted for the Gói 4 mount shape; unused —
    this endpoint is read-only). Mount in ``app.py``: ``app.include_router(
    create_router(ctx, auth, audit))`` before the ``/{path:path}`` catch-all.
    ``probes`` is test injection only (``doctor.Probes`` shape); production passes none."""

    router = APIRouter()

    @router.get("/api/monitor-page")
    async def monitor_page(request: Request) -> dict[str, Any]:
        if auth is not None:
            auth(request)
        return await build_monitor_page_payload(ctx, probes)

    @router.get("/api/monitor/services")
    async def monitor_services(request: Request) -> dict[str, Any]:
        """Health list for the FE (``Monitor.api.ts`` ``fetchServices`` / the
        ``fetchMonitorGraph`` fallback branch): the same 11 live-probed services
        as ``/api/monitor-page``, ALREADY NORMALIZED to the FE ``ServicesData``
        shape (``normalize_service`` — status in the FE vocabulary, ``last_error``
        a string, id ``kaggle-browser``, ``uptime_seconds`` from the raw
        ``uptime_ms``), plus
        the graph ``edges`` — ALWAYS a list, never ``null`` (gap 9.7), so the map
        renders edges whenever this endpoint answers. It builds the full
        ``/api/monitor-page`` payload and returns only services + edges, so it
        costs one full probe round — and, like the page, records that round's
        live probes into ``monitor_store`` health history (see the module
        docstring: history is only recorded while someone has the page open;
        there is no periodic job)."""
        if auth is not None:
            auth(request)
        payload = await build_monitor_page_payload(ctx, probes)
        return {"services": [normalize_service(s) for s in payload["services"]],
                "edges": normalized_edges()}

    return router
