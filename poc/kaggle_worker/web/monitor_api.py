"""GET /api/monitor-page — the Giám sát page's back end (UI rebuild, BE lane).

One payload: per-service health, the service graph, the merged
"Chi phí, ngưỡng & cảnh báo" table, and the alert rules + history. Nothing here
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

Routes: ``GET /api/monitor-page`` and ``GET /api/monitor/services`` (no prefix
beyond the path itself).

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

- ``uptime_ms`` is ``null`` for every service: no service exposes its start time
  through an API the web can call (gateway ``/status`` carries no ``started_at``,
  the web records none, a TCP probe returns no uptime, Docker ``version`` none);
- Postgres has no direct probe from the web process (its host/port are not in the
  config; it lives inside the Compose network, ``deploy/compose.yaml``) — the
  endpoint runs ``pg_isready -h postgres`` (the same check Compose itself uses
  in its healthcheck) and reports ``unknown`` when it does not answer outside a
  Compose deployment, ``down`` only inside one (where ``postgres`` is Kite's own
  database); a bare TCP connect is NOT used, it false-positives on any open port;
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
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Request

from ..journal import iso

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


# ------------------------------------------------------------------ probes
@dataclass
class Probes:
    """Everything that touches the machine, replaceable in tests (like doctor.Probes).

    ``tcp`` returns ``(connected, latency_ms)``; ``run`` returns ``(exit_code, output)``.
    """

    tcp: Callable[[str, int, float], tuple[bool, float | None]] = field(default=None)  # type: ignore[assignment]
    run: Callable[[list[str], float], tuple[int, str]] = field(default=None)  # type: ignore[assignment]
    browser_missing: Callable[[], str] = field(default=None)  # type: ignore[assignment]
    list_documents: Callable[[Path], list[dict]] = field(default=None)  # type: ignore[assignment]
    user_count: Callable[[Any], int] = field(default=None)  # type: ignore[assignment]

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


def _tcp_timed(host: str, port: int, timeout: float) -> tuple[bool, float | None]:
    """TCP connect, timed (``doctor._tcp`` shape, plus the latency the page shows)."""
    start = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, round((time.perf_counter() - start) * 1000, 1)
    except OSError:
        return False, None


def _run(command: list[str], timeout: float) -> tuple[int, str]:
    """One subprocess, like ``doctor._run`` (exit code, stdout + stderr)."""
    import subprocess

    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


# ------------------------------------------------------------------ helpers
def _service(service_id: str, status: str, *, latency_ms: float | None = None,
             last_error: dict | None = None, detail: str = "",
             source: str = "", uptime_reason: str = "") -> dict[str, Any]:
    """One service row; ``uptime_ms`` is always None (see the module docstring)."""
    return {"id": service_id, "label": SERVICE_LABELS[service_id], "status": status,
            "latency_ms": latency_ms, "uptime_ms": None,
            "uptime_note": UPTIME_NOTE.format(reason=uptime_reason),
            "last_error": last_error, "detail": detail, "source": source}


def _latest_gateway_error(journal: Any, worker_id: str | None = None) -> dict | None:
    """The newest failed gateway request (``outcome != "ok"``), optionally one worker's.

    Same records ``journal.show_task`` reads for its ``errors`` list; ``at``/``error``
    are the journal's own fields, nothing is invented when there is no failure.
    """
    latest = None
    for record in journal.read("gateway"):
        if record.get("outcome") == "ok" or not record.get("error"):
            continue
        if worker_id is not None and record.get("worker") != worker_id:
            continue
        latest = {"at": record.get("at"), "message": str(record.get("error"))[:300]}
    return latest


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
        out.append({"id": rule.get("id"), "worker_id": rule.get("worker_id"),
                    "metric": rule.get("metric"),
                    "metric_label": METRIC_LABELS.get(str(rule.get("metric")),
                                                      str(rule.get("metric"))),
                    "threshold": rule.get("threshold"), "enabled": bool(rule.get("enabled", True)),
                    "value": value,
                    "over": (isinstance(value, (int, float)) and not isinstance(value, bool)
                             and value >= float(rule.get("threshold") or 0)),
                    "source": "alerts.json"})
    return out


# ------------------------------------------------------------------ payload
async def build_monitor_page_payload(ctx: Any, probes: Probes | None = None) -> dict[str, Any]:
    """The GET /api/monitor-page response (no alert evaluation, no ntfy send).

    One deliberate write: this round's live probe results are recorded into
    ``monitor_store`` health history for the next read (unknown/not_configured
    probes are not recorded — "no probe" is not a failure)."""
    from .monitor import _month_start_utc, _workers_and_values
    from .monitor_alerts import load_state

    probes = probes or Probes()
    config = ctx.config()
    journal = ctx.journal()
    now = ctx.clock()
    services: list[dict[str, Any]] = []

    # ---- gateway (one call, timed; the worker services + costs reuse its status)
    gw_start = time.perf_counter()
    gateway_status: dict | None = None
    gateway_error: str | None = None
    try:
        gateway_status = await ctx.gateway("GET", "/status", None)
    except Exception as exc:                                  # gateway down, like monitor.py
        gateway_error = str(exc)[:300]
    gw_latency = round((time.perf_counter() - gw_start) * 1000, 1) if gateway_status is not None else None
    gw_workers = (gateway_status or {}).get("workers") or []
    gw_alive = sum(1 for w in gw_workers if w.get("alive"))
    if gateway_status is not None:
        last_error = _latest_gateway_error(journal)
        services.append(_service(
            "gateway", OK, latency_ms=gw_latency, last_error=last_error,
            detail=f"chạy; {gw_alive}/{len(gw_workers)} worker sống, "
                   f"{gateway_status.get('queued_jobs', 0)} request chờ, "
                   f"{gateway_status.get('running_jobs', 0)} đang chạy",
            source="gateway /status qua ctx.gateway",
            uptime_reason="gateway /status không trả thời gian khởi động"))
    else:
        services.append(_service(
            "gateway", DOWN, last_error={"at": iso(now), "message": gateway_error or "không gọi được gateway"},
            detail="không gọi được gateway /status",
            source="gateway /status qua ctx.gateway",
            uptime_reason="gateway /status không trả thời gian khởi động"))

    # ---- web (itself: a real round-trip through its own store)
    try:
        web_start = time.perf_counter()
        users = await asyncio.to_thread(probes.user_count, ctx.store)
        services.append(_service(
            "web", OK, latency_ms=round((time.perf_counter() - web_start) * 1000, 1),
            detail=f"đang phục vụ request này; store đọc được ({users} tài khoản)",
            source="Store.user_count() trong tiến trình web",
            uptime_reason="web không ghi thời gian khởi động"))
    except Exception as exc:
        services.append(_service(
            "web", DOWN, last_error={"at": iso(now), "message": str(exc)[:300]},
            detail="không đọc được store của web",
            source="Store.user_count() trong tiến trình web",
            uptime_reason="web không ghi thời gian khởi động"))

    # ---- temporal (TCP, like doctor.py)
    from ..doctor import _host_port

    host, port = _host_port(config.temporal_endpoint, 7233)
    connected, t_latency = await asyncio.to_thread(probes.tcp, host, port, 3.0)
    services.append(_service(
        "temporal", OK if connected else DOWN, latency_ms=t_latency,
        last_error=None if connected else {"at": iso(now),
                                           "message": f"không kết nối được {host}:{port}"},
        detail=f"{host}:{port} nhận kết nối" if connected else f"không kết nối được {host}:{port}",
        source="TCP tới config.temporal_endpoint (doctor._host_port)",
        uptime_reason="đầu đo TCP không trả thời gian chạy"))

    # ---- postgres (no host/port in the config: only the Compose service name.
    # A bare TCP connect is not a Postgres check — on this VM "postgres" resolves
    # to an unrelated host with an open 5432 that does not answer pg_isready — so
    # the probe is pg_isready itself (the check deploy/compose.yaml uses). Outside
    # a Compose deployment "postgres" is not Kite's database by construction, so a
    # failed probe is "unknown", never "down"; inside one it is Kite's own DB.)
    from .. import stack as _stack

    pg_start = time.perf_counter()
    pg_code, pg_output = await asyncio.to_thread(
        probes.run, ["pg_isready", "-h", "postgres", "-p", "5432", "-t", "2"], 10.0)
    pg_latency = round((time.perf_counter() - pg_start) * 1000, 1)
    pg_in_compose = _stack.in_compose()
    if pg_code == 0:
        services.append(_service(
            "postgres", OK, latency_ms=pg_latency,
            detail="postgres:5432 accepting connections (pg_isready)",
            source="pg_isready -h postgres (kiểm tra healthcheck của deploy/compose.yaml)",
            uptime_reason="pg_isready không trả thời gian chạy"))
    else:
        services.append(_service(
            "postgres", DOWN if pg_in_compose else UNKNOWN, latency_ms=pg_latency,
            detail=("pg_isready -h postgres không trả lời: "
                    + (pg_output.strip()[-200:] or "không có pg_isready hoặc không tới được host"))
                   + (" — đây là Postgres của Kite trong mạng Compose này"
                      if pg_in_compose else
                      " — không có đầu đo trực tiếp từ tiến trình web: host/port của "
                      "Postgres không có trong config, Postgres chỉ sống trong mạng Compose "
                      "(deploy/compose.yaml); không tới được postgres:5432 từ đây "
                      "không có nghĩa là Postgres chết"),
            source="pg_isready -h postgres (kiểm tra healthcheck của deploy/compose.yaml)",
            uptime_reason="pg_isready không trả thời gian chạy"))

    # ---- workers: relay / runpod / kaggle, from the gateway status + config
    live = {str(w.get("worker_id")): w for w in gw_workers}
    for group, label in (("relay", "Worker Relay"), ("runpod", "Worker RunPod"),
                         ("kaggle", "Worker Kaggle")):
        members = [p for p in config.providers if p.enabled and p.adapter in ("pull", "relay")
                   and (("kaggle" if p.adapter == "pull" else
                         "runpod" if p.relay is not None and p.relay.pod is not None
                         else "relay") == group)]
        if not members:
            services.append(_service(
                group, NOT_CONFIGURED, detail=f"không có worker {label} nào được cấu hình",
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
        last_error = None
        for p in members:
            last_error = (_latest_gateway_error(journal, p.effective_worker_id)
                          or _latest_launch_failure(journal, p.effective_worker_id)
                          or last_error)
        services.append(_service(
            group, OK if alive else DOWN, last_error=last_error,
            detail="; ".join(parts), source="gateway /status + config.providers",
            uptime_reason="gateway /status không trả thời gian khởi động của worker"))

    # ---- sandbox docker (doctor.py's compose guard + docker version check)
    sandbox = getattr(config, "sandbox", None)
    if sandbox is None:
        services.append(_service(
            "sandbox", NOT_CONFIGURED, detail="không cấu hình sandbox trong config",
            source="config.sandbox", uptime_reason="không có sandbox để đo"))
    else:
        from .. import stack

        if stack.in_compose() and not Path("/var/run/docker.sock").exists():
            services.append(_service(
                "sandbox", UNKNOWN,
                detail="chỉ container worker dùng Docker (triển khai Compose)",
                source="doctor.py: stack.in_compose() + /var/run/docker.sock",
                uptime_reason="docker version không trả thời gian chạy"))
        else:
            docker = list(sandbox.docker_command)
            code, output = await asyncio.to_thread(probes.run,
                                                   [*docker, "version", "--format", "{{.Server.Version}}"], 20.0)
            if code != 0:
                services.append(_service(
                    "sandbox", DOWN,
                    last_error={"at": iso(now), "message": output.strip()[-300:] or "không chạy được docker"},
                    detail="không chạy được docker version",
                    source="docker version (doctor.py)",
                    uptime_reason="docker version không trả thời gian chạy"))
            else:
                img_code, _ = await asyncio.to_thread(
                    probes.run, [*docker, "image", "inspect", "-f", "{{.Id}}", sandbox.image], 20.0)
                services.append(_service(
                    "sandbox", OK,
                    detail=f"docker server {output.strip()}; image {sandbox.image} "
                           + ("có sẵn" if img_code == 0 else "chưa có (cần kite sandbox build)"),
                    source="docker version + docker image inspect (doctor.py)",
                    uptime_reason="docker version không trả thời gian chạy"))

    # ---- kaggle browser (presence only: no live-session source exists)
    missing = await asyncio.to_thread(probes.browser_missing)
    services.append(_service(
        "kaggle_browser", OK if not missing else DOWN,
        detail=("có Playwright và Chromium" if not missing else f"thiếu {missing}")
               + " — trạng thái phiên đang chạy: chưa có dữ liệu thật",
        source="doctor.browser_missing()",
        uptime_reason="không có đầu đo phiên trình duyệt đang chạy"))

    # ---- knowledge store (a real read of the on-disk documents)
    try:
        docs = await asyncio.to_thread(probes.list_documents, ctx.state_dir)
        services.append(_service(
            "knowledge", OK,
            detail=f"{len(docs)} tài liệu trong kho",
            source="knowledge.list_documents(state_dir)",
            uptime_reason="kho tài liệu là file trên đĩa, không có tiến trình để đo thời gian chạy"))
    except Exception as exc:
        services.append(_service(
            "knowledge", DOWN, last_error={"at": iso(now), "message": str(exc)[:300]},
            detail="không đọc được kho tài liệu",
            source="knowledge.list_documents(state_dir)",
            uptime_reason="kho tài liệu là file trên đĩa, không có tiến trình để đo thời gian chạy"))

    # ---- ntfy (configured or not; never send a probe message)
    ntfy_ref = getattr(config, "notify", None).ntfy if getattr(config, "notify", None) is not None else None
    alert_state = load_state(ctx.state_dir)
    notified = [h for h in alert_state["history"] if isinstance(h, dict) and h.get("notified")]
    services.append(_service(
        "ntfy", OK if ntfy_ref else NOT_CONFIGURED,
        last_error=None,
        detail="đã cấu hình topic ntfy (lần gửi cảnh báo gần nhất: "
               f"{notified[-1].get('at') if notified else 'chưa gửi lần nào'})" if ntfy_ref
               else "chưa cấu hình ntfy (config.notify.ntfy trống): cảnh báo chỉ ghi vào lịch sử",
        source="config.notify.ntfy + monitor/alerts.json (history)",
        uptime_reason="ntfy là dịch vụ ngoài, web chỉ giữ URL topic"))

    # ---- costs + thresholds + alerts (Gói 8, reused — no re-evaluation here)
    workers, values = _workers_and_values(config, ctx.ledger(), journal, now,
                                          _month_start_utc(now), gateway_status)
    gpu_quota: dict | None = None
    if ctx.quota is not None:
        try:
            gpu_quota = await ctx.quota()
        except Exception:
            gpu_quota = None

    # ---- monitor_store (SQLite): health history, stored thresholds, stored alert
    # history. The store is where thresholds/alerts are KEPT; the engine above is
    # what FIRES. Reading the store never changes a live probe result and never
    # fires a rule: past probes only enrich ``uptime_note`` (and fill a missing
    # ``latency_ms`` from the last stored probe, marked as stored), stored
    # thresholds are reported alongside the engine rules, and this round's live
    # probe results are recorded for the next read. Any store error fails closed
    # to the pre-store behaviour (live probes + alerts.json only). With an empty
    # store the payload is byte-identical to before (the tests pin this).
    store_rules: list[dict] = []
    store_history: list[dict] = []
    try:
        from .monitor_alerts import METRIC_LABELS as _STORE_METRIC_LABELS
        from .monitor_store import MonitorStore, breached, monitor_db_path

        store = MonitorStore(monitor_db_path(ctx.state_dir))
        try:
            summaries = {s["id"]: store.health_summary(s["id"]) for s in services}
            latest = {row["service"]: row for row in store.latest_health()}
            live_latency = {s["id"]: s["latency_ms"] for s in services}
            for service in services:
                summary = summaries.get(service["id"]) or {}
                checks = summary.get("checks") or 0
                if checks:
                    uptime = summary.get("uptime_pct")
                    last_at = iso(summary["last_ts"]) if summary.get("last_ts") else "?"
                    note = (f"lịch sử đo trong monitor.sqlite3: uptime {uptime}% "
                            f"({checks} lần đo, gần nhất {last_at}) — thời gian chạy liên tục "
                            "không đo được, chỉ tỉ lệ lần đo đạt.")
                    stored_latency = (latest.get(service["id"]) or {}).get("latency_ms")
                    if service["latency_ms"] is None and isinstance(stored_latency, (int, float)):
                        service["latency_ms"] = stored_latency
                        note += (f" Phản hồi {stored_latency} ms là lần đo gần nhất đã lưu, "
                                 "không phải lần đo này.")
                    service["uptime_note"] = note
            # Record this round's live probes (only probes that really answered:
            # unknown/not_configured means "no probe", not a failure — recording it
            # as failed would poison the stored uptime).
            for service in services:
                if service["status"] in (OK, DOWN):
                    try:
                        store.record_health(
                            service["id"], ok=service["status"] == OK,
                            latency_ms=live_latency.get(service["id"]),
                            status="ok" if service["status"] == OK else "lỗi",
                            detail=service["detail"])
                    except Exception:
                        pass
            # Stored thresholds (worker + service scope) as report-only rules.
            service_by_id = {s["id"]: s for s in services}
            for row in store.list_thresholds():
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
                    "threshold": row["threshold"], "enabled": bool(row["enabled"]),
                    "value": value, "over": breached(row, value),
                    "source": "store", "formula": row.get("formula") or ""})
            for row in store.alert_history(limit=200):
                store_history.append({
                    "at": row["at"], "worker_id": row.get("worker_id"),
                    "service": row.get("service"), "metric": row["metric"],
                    "value": row.get("value"), "threshold": row.get("threshold"),
                    "message": row["message"], "level": row["level"],
                    "notified": False, "source": "store"})
        finally:
            store.close()
    except Exception:
        store_rules = []
        store_history = []

    rules = _rule_statuses(alert_state["rules"], values) + store_rules
    history = sorted([*alert_state["history"], *store_history],
                     key=lambda h: str(h.get("at") or ""))
    costs = {"workers": workers, "gpu_quota": gpu_quota,
             "totals": {"today_usd": round(sum(w["spend"]["today_usd"] for w in workers), 4),
                        "month_usd": round(sum(w["spend"]["month_usd"] for w in workers), 4)}}

    return {"generated_at": iso(now),
            "services": services,
            "edges": [{"from": f, "to": t, "label": label, "evidence": evidence}
                      for f, t, label, evidence in EDGES],
            "costs": costs,
            "alerts": {"rules": rules, "history": history,
                       "active_count": sum(1 for r in rules if r["over"] and r["enabled"]),
                       "ntfy_configured": bool(ntfy_ref),
                       "latest_alert": history[-1] if history else None},
            "notes": ["uptime_ms luôn null: chưa có dữ liệu thật về thời gian chạy của bất cứ "
                      "dịch vụ nào (xem uptime_note từng dịch vụ).",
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
        """Health list for the FE fallback (``Monitor.api.ts`` ``fetchServices``):
        the same 11 live-probed services as ``/api/monitor-page`` (store-enriched,
        same shape), without edges/costs/alerts. It exists so the page never falls
        back to ``deriveServices`` — latency "—" — while the monitor router is
        mounted at all. (It builds the full ``/api/monitor-page`` payload and
        returns only its services, so it costs one full probe round, not a thin
        probe — the shape, not the cost, is what is thin here.)"""
        if auth is not None:
            auth(request)
        payload = await build_monitor_page_payload(ctx, probes)
        return {"services": payload["services"]}

    return router
