"""State for the Monitor page (Giám sát): health history, per-worker cost, thresholds, alert history.

This module is the store only — it mounts no route and changes no existing file. It reads
the sources other modules already own and never writes back into them:

- ``spend.sqlite3`` (``spend_ledger.SpendStore``, ``<state_dir>/spend.sqlite3``) is the durable
  spend source: one row per settled charge, ``{worker, usd, ts}``. It carries no token counts,
  so a relay cost "per token" cannot be read out of it directly (see :func:`relay_token_cost`).
- the journal (``journal.Journal``, ``<state_dir>/journal/``): ``gateway`` lines carry
  ``worker`` + ``run_s`` + ``prompt_tokens`` / ``completion_tokens`` / ``cached_tokens`` per
  finished request (``journal.request_record``), and ``spend`` lines with ``kind == "pod"``
  carry RunPod ``hours`` (``pods._accrue`` flushes them on stop / flush interval).
- worker prices, caps and quotas live in ``config.yaml`` and are passed in by the caller;
  this module never re-enters a price, a cap or a quota.

Own state lives in one new SQLite file, ``<state_dir>/monitor/monitor.sqlite3`` (WAL mode,
created with the process umask — 0640 under the deployment umask 027, same pattern as
``SpendStore``; it stores health / threshold / alert rows only, never secrets, so no
stricter mode is needed):

- ``health_checks`` — one row per probe: service, epoch ``ts``, ``ok``, ``latency_ms``,
  ``status`` (``ok`` / ``cảnh báo`` / ``lỗi`` — the words ``doctor`` returns), ``detail``.
  The caller measures the latency around its own probe (gateway ``/status``,
  ``/api/system/doctor``, a worker heartbeat); this module only stores it.
- ``thresholds`` — one row per (scope, target, metric): the set value, the operator, the
  window the value is measured over, and ``formula`` — a short text saying exactly how the
  measured value is computed, so a threshold is never a bare number.
- ``alert_history`` — one row per firing: time, worker and/or service, metric, level
  (``info`` / ``warning`` / ``critical``), measured value, threshold, message.

How each number is computed (the same formulas ``web/monitor.py`` already reports):

- relay, settled USD: sum of ``spend.sqlite3`` rows for the worker whose ``ts`` falls in the
  current UTC day / UTC month (``relay._day`` / ``relay._month``: ``gmtime``). Authoritative —
  this is the money the caps in ``relay.SpendLedger`` enforce.
- relay, per token: sum the journal ``gateway`` records for the worker (same UTC day/month
  window), then price them with the worker's configured prices exactly as
  ``relay.RelaySpec.cost`` does — ``(fresh * price_in + cached * cached_price
  + completion * price_out) / 1_000_000`` where ``fresh = prompt - cached`` (the journal
  never records Anthropic cache-write tokens, so those price at ``price_in`` here and the
  result is labelled an estimate, not settled money). Token counts come from the journal,
  USD comes from ``spend.sqlite3``; the two agree only when every finished request settled.
- Kaggle: ``used = sum(run_s)`` over the journal ``gateway`` records of the last 7 days
  (Kaggle's weekly quota, 30 h/week); ``pct_used = used / quota_gpu_seconds * 100``.
  Cost is 0 USD — quota hours, not money. A record without a usable timestamp is counted,
  never silently dropped (same rule as ``monitor._kaggle_used_seconds``).
- RunPod: ``hours_month = sum(hours)`` over journal ``spend`` records with ``kind == "pod"``
  at/after the UTC month start (same rule as ``monitor._runpod_hours_month``: the
  journal read's ``since`` filter drops a record without a usable timestamp, which
  defaults to ``ts`` 0 there — unlike the Kaggle rule, a dateless pod record is NOT
  counted); ``cost_month_usd`` is the settled USD from ``spend.sqlite3`` for that
  worker in the same month; ``hours * price_hour`` is shown alongside as an
  estimate. Hours accrued since the last flush are in neither source yet (``pods._accrue``).

Apply / rollback (idempotent):

- Apply: drop this one file next to the other web modules; nothing else changes, no
  migration, no route is wired — the page keeps reading ``GET /api/monitor`` and
  ``state_dir/monitor/alerts.json`` exactly as before until a later, separately approved
  step wires a route to this store. Creating the store twice, or opening an existing file,
  only runs ``CREATE TABLE IF NOT EXISTS``.
- Thresholds are upserts on ``(scope, target, metric)``: setting the same threshold twice
  updates the one row instead of duplicating it. Health rows are unique on
  ``(service, ts)`` and alert rows on ``(ts, worker_id, service, metric)``: replaying the
  same probe / firing is ignored, not double-counted.
- Rollback: delete ``<state_dir>/monitor/monitor.sqlite3`` (plus its ``-wal`` / ``-shm``)
  and this file with its test; the monitor page, the alerts file and the spend ledger are
  untouched because they never import this module.

What this module deliberately does NOT do: evaluate rules or send ntfy (that is
``web/monitor_alerts.py`` — its ``alerts.json`` rules stay the single place that fires),
decide which services exist, or store secrets / tokens / prompts.
"""

from __future__ import annotations

import calendar
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from ..journal import iso

# Kaggle's GPU quota resets weekly (30 h/week); "used" is the last 7 days, as in monitor.py.
KAGGLE_WINDOW_SECONDS = 7 * 86400
# Health history is kept 30 days and at most this many rows per service; alert history
# keeps the newest 500 firings (alerts.json keeps 200 — SQLite is cheap, the page pages).
HEALTH_RETENTION_SECONDS = 30 * 86400
MAX_HEALTH_ROWS_PER_SERVICE = 10_000
MAX_ALERT_HISTORY = 500

LEVELS = ("info", "warning", "critical")
SCOPES = ("worker", "service")
OPERATORS = (">=", ">")

# Metrics a threshold may watch. Worker metrics are the ones monitor.py already computes
# (``metric_values``); service metrics are the ones a health probe produces.
WORKER_METRICS = ("cost_day_pct", "cost_month_pct", "kaggle_quota_pct", "runpod_month_usd")
SERVICE_METRICS = ("latency_ms", "uptime_pct", "ok")
METRICS = WORKER_METRICS + SERVICE_METRICS


def monitor_db_path(state_dir: str | Path) -> Path:
    """``<state_dir>/monitor/monitor.sqlite3`` — next to, never inside, the spend ledger."""
    return Path(state_dir) / "monitor" / "monitor.sqlite3"


# Việc 8: one MonitorStore per state dir per process. Constructing the store
# runs the schema DDL + a commit; doing that on every monitor-page poll cost
# hundreds of milliseconds under load. The store is internally locked and
# safe to share across threads; callers must not close the shared instance.
_STORE_CACHE: dict[str, MonitorStore] = {}
_STORE_CACHE_LOCK = threading.Lock()


def monitor_store_for(state_dir: str | Path) -> MonitorStore:
    """The shared MonitorStore for ``state_dir`` (created on first use)."""
    path = monitor_db_path(state_dir)
    with _STORE_CACHE_LOCK:
        store = _STORE_CACHE.get(str(path))
        if store is None:
            store = MonitorStore(path)
            _STORE_CACHE[str(path)] = store
        return store


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _month(ts: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(ts))


def _pct(spent: float, cap: float | None) -> float | None:
    if cap is None or cap <= 0:
        return None
    return round(spent / cap * 100, 1)


# ------------------------------------------------------------------ pure cost maths
def relay_cost_from_spend(records: Iterable[dict], worker: str, now: float) -> dict[str, float]:
    """Settled relay USD for one worker, from ``SpendStore.records()`` rows.

    ``{today_usd, month_usd}`` — sums of ``usd`` whose ``ts`` falls in the current UTC day /
    month (``relay._day`` / ``_month``). Rows with a bad worker/usd/ts are skipped, like
    ``SpendLedger`` does; this is the authoritative money (caps enforce on it).
    """
    today = month = 0.0
    day_key, month_key = _day(now), _month(now)
    for r in records:
        if r.get("worker") != worker:
            continue
        usd, ts = r.get("usd"), r.get("ts")
        if not isinstance(usd, (int, float)) or not isinstance(ts, (int, float)):
            continue
        if _day(ts) == day_key:
            today += float(usd)
        if _month(ts) == month_key:
            month += float(usd)
    return {"today_usd": round(today, 4), "month_usd": round(month, 4)}


def relay_token_cost(records: Iterable[dict], worker: str, *, price_in: float, price_out: float,
                     price_cached: float | None = None, since: float | None = None) -> dict[str, Any]:
    """Per-token relay cost for one worker, from journal ``gateway`` records — an estimate.

    Sums ``prompt_tokens`` / ``completion_tokens`` / ``cached_tokens`` over the worker's
    finished requests (``since`` bounds the window; ``None`` means all records), then prices
    them exactly as ``relay.RelaySpec.cost``: ``fresh = prompt - cached`` tokens at
    ``price_in``, cached tokens at ``price_cached`` (``price_in`` when unset), completion
    tokens at ``price_out``, all per million tokens. The journal never records Anthropic
    cache-write tokens, so those price at ``price_in`` here. ``cost_usd`` is therefore a
    recomputation from usage, NOT settled money — compare it with
    :func:`relay_cost_from_spend` (``spend.sqlite3``) and trust the ledger when they differ.
    """
    prompt = completion = cached = 0
    for r in records:
        if r.get("worker") != worker:
            continue
        ts = r.get("ts")
        if since is not None and isinstance(ts, (int, float)) and ts < since:
            continue
        prompt += int(r.get("prompt_tokens") or 0)
        completion += int(r.get("completion_tokens") or 0)
        cached += int(r.get("cached_tokens") or 0)
    cached_price = price_in if price_cached is None else price_cached
    fresh = max(prompt - cached, 0)
    cost = (fresh * price_in + cached * cached_price + completion * price_out) / 1_000_000
    return {"prompt_tokens": prompt, "completion_tokens": completion, "cached_tokens": cached,
            "cost_usd": round(cost, 4),
            "source": "journal gateway usage x config prices (estimate — compare with"
                      " spend.sqlite3 settled USD, trust the ledger when they differ)"}


def kaggle_usage(records: Iterable[dict], worker: str, quota_gpu_seconds: int,
                 now: float) -> dict[str, Any]:
    """Kaggle GPU usage for one worker: ``used`` GPU-seconds in the last 7 days, vs quota.

    Same rule as ``monitor._kaggle_used_seconds``: only records with a numeric ``ts`` older
    than the window are left out; a record without a usable timestamp is counted.
    A record whose ``run_s`` is not a number (string, bool, list, dict — a corrupt
    journal line) is skipped, not added: adding it would raise ``TypeError`` and take
    the whole page down. Same guard as ``monitor._kaggle_used_seconds`` and
    ``overview_store._kaggle_used_seconds``.
    """
    since = now - KAGGLE_WINDOW_SECONDS
    used = 0.0
    for r in records:
        if r.get("worker") != worker:
            continue
        ts = r.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) \
                and (not math.isfinite(ts) or ts < since):
            continue
        run_s = r.get("run_s")
        if isinstance(run_s, bool) or not isinstance(run_s, (int, float)) \
                or not math.isfinite(run_s):
            continue
        used += run_s
    used = round(float(used), 1)
    quota = int(quota_gpu_seconds)
    return {"quota_gpu_seconds": quota, "used_gpu_seconds": used,
            "remaining_gpu_seconds": round(quota - used, 1),
            "pct_used": _pct(used, quota if quota > 0 else None),
            "used_source": "journal"}


def runpod_cost(journal_spend: Iterable[dict], spend_records: Iterable[dict], worker: str,
                *, price_hour: float | None, now: float) -> dict[str, Any]:
    """RunPod cost for one worker: hours this UTC month + settled USD.

    ``running_hours_month`` sums ``hours`` over journal ``spend`` records with
    ``kind == "pod"`` at/after the UTC month start — the same rule as
    ``monitor._runpod_hours_month`` (``journal.read("spend", month_start)``): a record
    without a usable timestamp defaults to ``ts`` 0 in that filter and is dropped,
    never counted. ``cost_month_usd`` sums the settled USD from ``spend.sqlite3``
    rows for the worker in the same month (authoritative); ``estimated_usd`` is
    ``hours * price_hour`` (``None`` without a price). Hours accrued since the last
    flush are in neither source yet — ``pods._accrue`` flushes on stop or on its
    flush interval, so a running pod reads low until the next flush.
    """
    current = time.gmtime(now)
    month_start = float(calendar.timegm(
        (current.tm_year, current.tm_mon, 1, 0, 0, 0, 0, 0, 0)))
    hours = 0.0
    for r in journal_spend:
        if r.get("kind") != "pod" or r.get("worker") != worker:
            continue
        ts = r.get("ts")
        if not isinstance(ts, (int, float)) or ts < month_start:
            continue
        hours += float(r.get("hours") or 0)
    hours = round(hours, 4)
    settled = relay_cost_from_spend(spend_records, worker, now)
    estimated = round(hours * price_hour, 4) if price_hour is not None else None
    return {"price_hour": price_hour, "running_hours_month": hours,
            "cost_month_usd": settled["month_usd"], "cost_today_usd": settled["today_usd"],
            "estimated_usd": estimated,
            "source": "hours: journal spend kind=pod; USD: spend.sqlite3 (settled)"}


def worker_cost(worker_id: str, kind: str, *, spend_records: Iterable[dict],
                journal_gateway: Iterable[dict], journal_spend: Iterable[dict],
                price_in: float = 0.0, price_out: float = 0.0, price_cached: float | None = None,
                quota_gpu_seconds: int = 0, pod_price_hour: float | None = None,
                now: float) -> dict[str, Any]:
    """One worker's cost block, in the shape ``GET /api/monitor`` already reports.

    ``kind`` is ``kaggle`` / ``runpod`` / a relay kind (``openai`` / ``anthropic`` / ...).
    Only the sections that apply to the kind are filled; the others are ``None``. Lists are
    consumed once, so pass fresh iterables (or ``list(...)``) when reusing a source.
    """
    spend_records = list(spend_records)
    journal_gateway = list(journal_gateway)
    journal_spend = list(journal_spend)
    settled = relay_cost_from_spend(spend_records, worker_id, now)
    relay = {"today_usd": settled["today_usd"], "month_usd": settled["month_usd"],
             "tokens": relay_token_cost(journal_gateway, worker_id, price_in=price_in,
                                        price_out=price_out, price_cached=price_cached,
                                        since=None)}
    kaggle = kaggle_usage(journal_gateway, worker_id, quota_gpu_seconds, now) \
        if kind == "kaggle" else None
    runpod = runpod_cost(journal_spend, spend_records, worker_id, price_hour=pod_price_hour,
                         now=now) if kind == "runpod" else None
    return {"id": worker_id, "type": kind, "spend": settled, "relay": relay,
            "kaggle": kaggle, "runpod": runpod}


# ------------------------------------------------------------------ thresholds: pure check
def breached(threshold: dict, value: float | None) -> bool:
    """Whether a measured ``value`` trips a stored threshold row (``>=`` or ``>``).

    ``None`` (no usable measurement — e.g. no cap, no probe yet) never trips. A malformed
    row (bad operator / threshold) never trips either; it is the setter's job to reject it.
    """
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if not math.isfinite(value):
        return False
    limit = threshold.get("threshold")
    if (isinstance(limit, bool) or not isinstance(limit, (int, float))
            or not math.isfinite(limit)):
        return False
    operator = threshold.get("operator", ">=")
    if operator == ">=":
        return float(value) >= float(limit)
    if operator == ">":
        return float(value) > float(limit)
    return False


class MonitorStore:
    """Health history + thresholds + alert history for the Monitor page, in one SQLite file."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS health_checks (
                id INTEGER PRIMARY KEY,
                service TEXT NOT NULL, ts REAL NOT NULL, ok INTEGER NOT NULL,
                latency_ms REAL, status TEXT, detail TEXT,
                UNIQUE(service, ts));
            CREATE INDEX IF NOT EXISTS health_service_ts ON health_checks (service, ts);
            CREATE TABLE IF NOT EXISTS thresholds (
                id INTEGER PRIMARY KEY,
                scope TEXT NOT NULL CHECK(scope IN ('worker', 'service')),
                target TEXT NOT NULL, metric TEXT NOT NULL, threshold REAL NOT NULL,
                operator TEXT NOT NULL DEFAULT '>=', window_seconds REAL,
                formula TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                UNIQUE(scope, target, metric));
            CREATE TABLE IF NOT EXISTS alert_history (
                id INTEGER PRIMARY KEY,
                ts REAL NOT NULL, worker_id TEXT, service TEXT, metric TEXT NOT NULL,
                level TEXT NOT NULL CHECK(level IN ('info', 'warning', 'critical')),
                value REAL, threshold REAL, message TEXT NOT NULL);
            -- The dedup key, with NULLs coalesced: a plain UNIQUE(ts, worker_id, service,
            -- metric) would treat two NULL services as different rows and let the same
            -- firing in twice (SQLite: NULL != NULL in a unique constraint).
            CREATE UNIQUE INDEX IF NOT EXISTS alert_history_dedup ON alert_history
                (ts, COALESCE(worker_id, ''), COALESCE(service, ''), metric);
            CREATE INDEX IF NOT EXISTS alert_history_ts ON alert_history (ts);
            """)
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ------------------------------------------------------------------ health
    def record_health(self, service: str, *, ok: bool, latency_ms: float | None = None,
                      status: str | None = None, detail: str | None = None,
                      ts: float | None = None) -> bool:
        """Append one probe result; False when the same ``(service, ts)`` is already stored.

        ``latency_ms`` is the caller's measured round-trip (``None`` when the probe has no
        timing — a doctor check, for example). ``status`` is the probe's own word
        (``ok`` / ``cảnh báo`` / ``lỗi``); when omitted it follows ``ok``.
        """
        service = (service or "").strip()
        if not service:
            raise ValueError("service không được để trống")
        if latency_ms is not None and (isinstance(latency_ms, bool)
                                       or not isinstance(latency_ms, (int, float))
                                       or not math.isfinite(latency_ms) or latency_ms < 0):
            raise ValueError("latency_ms phải là số mili-giây không âm")
        ts = self.clock() if ts is None else float(ts)
        status = status or ("ok" if ok else "lỗi")
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO health_checks (service, ts, ok, latency_ms, status, detail)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (service, ts, 1 if ok else 0,
                 None if latency_ms is None else float(latency_ms),
                 status, detail))
            self._db.commit()
            if cur.rowcount == 0:
                return False
            self._prune_health_locked(service, ts)
            return True

    def _prune_health_locked(self, service: str, now: float, *, commit: bool = True) -> None:
        """Keep a service's history bounded: drop rows older than 30 days, then the oldest
        past 10 000 rows. Runs inside the write lock, after an insert."""
        self._db.execute(
            "DELETE FROM health_checks WHERE service = ? AND ts < ?",
            (service, now - HEALTH_RETENTION_SECONDS))
        self._db.execute(
            "DELETE FROM health_checks WHERE service = ? AND id NOT IN "
            "(SELECT id FROM health_checks WHERE service = ? ORDER BY ts DESC LIMIT ?)",
            (service, service, MAX_HEALTH_ROWS_PER_SERVICE))
        if commit:
            self._db.commit()

    @staticmethod
    def _health_row(row: tuple) -> dict[str, Any]:
        _id, service, ts, ok, latency_ms, status, detail = row
        return {"id": _id, "service": service, "ts": ts, "at": iso(ts), "ok": bool(ok),
                "latency_ms": latency_ms, "status": status, "detail": detail}

    def health_history(self, service: str, *, since: float | None = None,
                       limit: int = 500) -> list[dict[str, Any]]:
        """A service's probes, oldest first (chart order); at most ``limit``, newest kept."""
        with self._lock:
            if since is None:
                rows = self._db.execute(
                    "SELECT * FROM health_checks WHERE service = ? ORDER BY ts DESC LIMIT ?",
                    (service, max(1, limit))).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT * FROM health_checks WHERE service = ? AND ts >= ?"
                    " ORDER BY ts DESC LIMIT ?",
                    (service, float(since), max(1, limit))).fetchall()
        return [self._health_row(r) for r in reversed(rows)]

    def latest_health(self, service: str | None = None) -> dict[str, Any] | list[dict[str, Any]] | None:
        """The newest probe per service (all services), or one service's newest probe."""
        with self._lock:
            if service is not None:
                row = self._db.execute(
                    "SELECT * FROM health_checks WHERE service = ? ORDER BY ts DESC LIMIT 1",
                    (service,)).fetchone()
                return None if row is None else self._health_row(row)
            rows = self._db.execute(
                "SELECT * FROM health_checks WHERE id IN "
                "(SELECT MAX(id) FROM health_checks GROUP BY service)").fetchall()
        return [self._health_row(r) for r in rows]

    @staticmethod
    def _summary_row(service: str, checks: int, ok: int, avg_latency: float | None,
                     max_latency: float | None, last_ts: float | None,
                     last_ok: int | None) -> dict[str, Any]:
        return {"service": service, "checks": checks, "ok": ok, "failed": checks - ok,
                "uptime_pct": round(ok / checks * 100, 1) if checks else None,
                "avg_latency_ms": round(avg_latency, 1) if avg_latency is not None else None,
                "max_latency_ms": max_latency,
                "last_ts": last_ts,
                "last_ok": bool(last_ok) if last_ok is not None else None}

    def health_summary(self, service: str, *, since: float | None = None) -> dict[str, Any]:
        """Uptime + latency over a service's probes (``since`` bounds the window).

        ``uptime_pct`` is ``ok / checks * 100`` (one decimal, ``None`` with no probes);
        ``avg_latency_ms`` / ``max_latency_ms`` cover only probes that carried a timing.

        Việc 8: aggregated in SQL instead of loading up to 10 000 rows into
        Python per service per monitor-page poll (the prune on insert keeps
        at most MAX_HEALTH_ROWS_PER_SERVICE rows, so the aggregate covers
        exactly the rows the old code averaged). ``UNIQUE(service, ts)``
        makes the newest row unambiguous."""
        where = "service = ?" + (" AND ts >= ?" if since is not None else "")
        params: tuple = (service,) if since is None else (service, float(since))
        with self._lock:
            checks, ok, avg_latency, max_latency, last_ts = self._db.execute(
                f"SELECT COUNT(*), COALESCE(SUM(ok), 0), AVG(latency_ms),"
                f" MAX(latency_ms), MAX(ts) FROM health_checks WHERE {where}",
                params).fetchone()
            last_ok = None
            if checks:
                row = self._db.execute(
                    f"SELECT ok FROM health_checks WHERE {where} ORDER BY ts DESC LIMIT 1",
                    params).fetchone()
                last_ok = row[0] if row else None
        return self._summary_row(service, checks, ok, avg_latency, max_latency,
                                 last_ts, last_ok)

    def health_summaries(self) -> dict[str, dict[str, Any]]:
        """``health_summary`` for every service in two queries (Việc 8: the
        monitor page asked once per service — 11 round-trips of up to
        10 000 rows each, on every poll)."""
        with self._lock:
            aggregates = self._db.execute(
                "SELECT service, COUNT(*), COALESCE(SUM(ok), 0), AVG(latency_ms),"
                " MAX(latency_ms), MAX(ts) FROM health_checks GROUP BY service").fetchall()
            last_oks = dict(self._db.execute(
                "SELECT service, ok FROM health_checks WHERE (service, ts) IN"
                " (SELECT service, MAX(ts) FROM health_checks GROUP BY service)").fetchall())
        return {service: self._summary_row(service, checks, ok, avg_latency,
                                            max_latency, last_ts, last_oks.get(service))
                for service, checks, ok, avg_latency, max_latency, last_ts in aggregates}

    def record_health_many(self, entries: list[dict[str, Any]]) -> list[bool]:
        """``record_health`` for a whole probe round in one transaction.

        Same per-entry validation and dedup (``INSERT OR IGNORE`` on
        ``(service, ts)``), same prune per inserted service — but one commit
        instead of two per service (Việc 8: a monitor-page poll paid ~22
        fsync commits recording its own probes). An entry that fails
        validation is skipped (``False``), never aborting the round."""
        prepared: list[tuple[str, float, int, float | None, str, str | None]] = []
        results: list[bool] = []
        for entry in entries:
            service = (entry.get("service") or "").strip()
            latency_ms = entry.get("latency_ms")
            ok = bool(entry.get("ok"))
            if not service or (latency_ms is not None and (
                    isinstance(latency_ms, bool)
                    or not isinstance(latency_ms, (int, float))
                    or not math.isfinite(latency_ms) or latency_ms < 0)):
                results.append(False)
                continue
            prepared.append((service, self.clock(), 1 if ok else 0,
                             None if latency_ms is None else float(latency_ms),
                             entry.get("status") or ("ok" if ok else "lỗi"),
                             entry.get("detail")))
            results.append(True)  # provisional; cleared below when ignored
        if not prepared:
            return results
        inserted: list[str] = []
        index = 0
        with self._lock:
            for position, entry in enumerate(entries):
                if not results[position]:
                    continue
                service, ts, ok_int, latency, status, detail = prepared[index]
                index += 1
                cur = self._db.execute(
                    "INSERT OR IGNORE INTO health_checks"
                    " (service, ts, ok, latency_ms, status, detail) VALUES (?, ?, ?, ?, ?, ?)",
                    (service, ts, ok_int, latency, status, detail))
                if cur.rowcount == 0:
                    results[position] = False
                else:
                    inserted.append(service)
            for service in dict.fromkeys(inserted):
                self._prune_health_locked(service, self.clock(), commit=False)
            self._db.commit()
        return results

    # ------------------------------------------------------------------ thresholds
    def set_threshold(self, scope: str, target: str, metric: str, threshold: float, *,
                      operator: str = ">=", window_seconds: float | None = None,
                      formula: str = "", enabled: bool = True) -> dict[str, Any]:
        """Create or update one threshold — idempotent on ``(scope, target, metric)``.

        ``formula`` must say how the measured value is computed (e.g.
        ``"chi ngày / trần ngày * 100, UTC, từ spend.sqlite3"``); a threshold without a
        formula is stored with ``""`` and the page should show it as unexplained. Returns
        the stored row; calling twice with the same values returns the same ``id``.
        """
        if scope not in SCOPES:
            raise ValueError("scope phải là 'worker' hoặc 'service'")
        target = (target or "").strip()
        metric = (metric or "").strip()
        if not target:
            raise ValueError("target không được để trống (worker_id hoặc tên dịch vụ)")
        if not metric:
            raise ValueError("metric không được để trống")
        allowed = WORKER_METRICS if scope == "worker" else SERVICE_METRICS
        if metric not in allowed:
            raise ValueError(f"metric của {scope} phải là một trong: {', '.join(allowed)}")
        if (isinstance(threshold, bool) or not isinstance(threshold, (int, float))
                or not math.isfinite(threshold) or threshold < 0):
            raise ValueError("threshold phải là số không âm")
        if operator not in OPERATORS:
            raise ValueError("operator phải là '>=' hoặc '>'")
        if window_seconds is not None and (isinstance(window_seconds, bool)
                                           or not isinstance(window_seconds, (int, float))
                                           or not math.isfinite(window_seconds)
                                           or window_seconds <= 0):
            raise ValueError("window_seconds phải là số giây dương")
        now = self.clock()
        with self._lock:
            self._db.execute(
                "INSERT INTO thresholds (scope, target, metric, threshold, operator,"
                " window_seconds, formula, enabled, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(scope, target, metric) DO UPDATE SET"
                " threshold = excluded.threshold, operator = excluded.operator,"
                " window_seconds = excluded.window_seconds, formula = excluded.formula,"
                " enabled = excluded.enabled, updated_at = excluded.updated_at",
                (scope, target, metric, float(threshold), operator,
                 None if window_seconds is None else float(window_seconds),
                 formula, 1 if enabled else 0, now, now))
            self._db.commit()
            row = self._db.execute(
                "SELECT * FROM thresholds WHERE scope = ? AND target = ? AND metric = ?",
                (scope, target, metric)).fetchone()
        return self._threshold_row(row)

    @staticmethod
    def _threshold_row(row: tuple) -> dict[str, Any]:
        (_id, scope, target, metric, threshold, operator, window_seconds, formula, enabled,
         created_at, updated_at) = row
        return {"id": _id, "scope": scope, "target": target, "metric": metric,
                "threshold": threshold, "operator": operator, "window_seconds": window_seconds,
                "formula": formula, "enabled": bool(enabled),
                "created_at": created_at, "updated_at": updated_at}

    def get_threshold(self, scope: str, target: str, metric: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM thresholds WHERE scope = ? AND target = ? AND metric = ?",
                (scope, target, metric)).fetchone()
        return None if row is None else self._threshold_row(row)

    def list_thresholds(self, *, scope: str | None = None, target: str | None = None,
                        enabled_only: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM thresholds"
        conds, args = [], []
        if scope is not None:
            conds.append("scope = ?")
            args.append(scope)
        if target is not None:
            conds.append("target = ?")
            args.append(target)
        if enabled_only:
            conds.append("enabled = 1")
        if conds:
            query += " WHERE " + " AND ".join(conds)
        query += " ORDER BY scope, target, metric"
        with self._lock:
            rows = self._db.execute(query, args).fetchall()
        return [self._threshold_row(r) for r in rows]

    def delete_threshold(self, scope: str, target: str, metric: str) -> bool:
        """Drop one threshold; False when there is no such row (nothing else is touched)."""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM thresholds WHERE scope = ? AND target = ? AND metric = ?",
                (scope, target, metric))
            self._db.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------ alert history
    def record_alert(self, *, worker_id: str | None = None, service: str | None = None,
                     metric: str, level: str, value: float | None = None,
                     threshold: float | None = None, message: str,
                     ts: float | None = None) -> dict[str, Any] | None:
        """Append one firing to history; None when the same firing was already recorded.

        Exactly one of ``worker_id`` / ``service`` names what fired (a worker rule names
        the worker, a service rule names the service); ``level`` is ``info`` / ``warning`` /
        ``critical``. History keeps the newest 500 rows.
        """
        if level not in LEVELS:
            raise ValueError("level phải là một trong: " + ", ".join(LEVELS))
        if not (worker_id or service):
            raise ValueError("cảnh báo phải ghi worker_id hoặc service")
        if not (message or "").strip():
            raise ValueError("message không được để trống")
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                  or not math.isfinite(value)):
            raise ValueError("value phải là một số")
        if threshold is not None and (isinstance(threshold, bool)
                                      or not isinstance(threshold, (int, float))
                                      or not math.isfinite(threshold)):
            raise ValueError("threshold phải là một số")
        ts = self.clock() if ts is None else float(ts)
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO alert_history"
                " (ts, worker_id, service, metric, level, value, threshold, message)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, worker_id, service, metric, level,
                 None if value is None else float(value),
                 None if threshold is None else float(threshold), message))
            self._db.commit()
            if cur.rowcount == 0:
                return None
            row_id = cur.lastrowid
            self._db.execute(
                "DELETE FROM alert_history WHERE id NOT IN "
                "(SELECT id FROM alert_history ORDER BY ts DESC, id DESC LIMIT ?)",
                (MAX_ALERT_HISTORY,))
            self._db.commit()
            row = self._db.execute(
                "SELECT * FROM alert_history WHERE id = ?", (row_id,)).fetchone()
        return self._alert_row(row)

    @staticmethod
    def _alert_row(row: tuple) -> dict[str, Any]:
        _id, ts, worker_id, service, metric, level, value, threshold, message = row
        return {"id": _id, "ts": ts, "at": iso(ts), "worker_id": worker_id, "service": service,
                "metric": metric, "level": level, "value": value, "threshold": threshold,
                "message": message}

    def alert_history(self, *, worker_id: str | None = None, service: str | None = None,
                      metric: str | None = None, level: str | None = None,
                      since: float | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Firings, newest first; filter by worker / service / metric / level / time."""
        query = "SELECT * FROM alert_history"
        conds, args = [], []
        if worker_id is not None:
            conds.append("worker_id = ?")
            args.append(worker_id)
        if service is not None:
            conds.append("service = ?")
            args.append(service)
        if metric is not None:
            conds.append("metric = ?")
            args.append(metric)
        if level is not None:
            conds.append("level = ?")
            args.append(level)
        if since is not None:
            conds.append("ts >= ?")
            args.append(float(since))
        if conds:
            query += " WHERE " + " AND ".join(conds)
        query += " ORDER BY ts DESC, id DESC LIMIT ?"
        args.append(max(1, limit))
        with self._lock:
            rows = self._db.execute(query, args).fetchall()
        return [self._alert_row(r) for r in rows]
