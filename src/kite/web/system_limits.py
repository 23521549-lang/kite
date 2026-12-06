"""System-wide cost limits — the read side, shared by two routers.

The limits themselves (whole-system daily/monthly USD caps, the Kaggle GPU
quota in hours, and the warning percentage) live in ``settings-limits.json``
next to ``config.yaml`` — NOT in ``config.yaml``, because ``config.py`` has
no system-limits field and a new top-level config key would be silently
dropped by any writer that round-trips the validated schema.

Two routers read them:

- ``web/settings_api.py`` serves ``GET``/``PUT /api/settings/limits`` for
  the Settings page (the write side — atomic save, validation, audit —
  stays there);
- ``web/monitor_api.py`` folds the same ``system`` + ``progress`` blocks
  into the ``GET /api/monitor-page`` payload, so the Giám sát page reads
  its cost-table thresholds from the payload it already polls instead of
  fetching the limits endpoint separately (V4-8b: the page's initial
  endpoint set must not grow).

The read logic lives here, in a helper neither router owns, because the
import contracts (``.importlinter`` C2/C3) forbid a router importing
another router or another page's store: both routers import this module,
and neither re-implements the parsing or the progress computation — the
two surfaces therefore always report the same numbers.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

SYSTEM_LIMITS_FILE = "settings-limits.json"
SYSTEM_LIMITS_DEFAULT = {"daily_usd": None, "monthly_usd": None,
                         "kaggle_quota_hours": None, "warn_pct": 80.0}
MAX_KAGGLE_QUOTA_HOURS = 168.0   # one week: a weekly GPU quota cannot exceed the week itself
_KAGGLE_WEEK_SECONDS = 7 * 24 * 3600


def system_limits_path(ctx: Any) -> Path:
    return ctx.state_dir / SYSTEM_LIMITS_FILE


def load_system_limits(ctx: Any) -> tuple[dict[str, Any], bool]:
    """The system-wide limits and whether the file was corrupt.

    A missing file is the defaults (no system caps, warn at 80%). A corrupt
    file (bad JSON, unknown keys, wrong types, out-of-range values) also
    reads as the defaults, but flagged — the page keeps working. A save
    that changes a value rewrites (and so repairs) the file; re-saving
    values identical to the defaults writes nothing, so the corrupt file
    stays and GET keeps reporting ``corrupt == true`` until a value
    actually changes."""
    limits = dict(SYSTEM_LIMITS_DEFAULT)
    path = system_limits_path(ctx)
    if not path.is_file():
        # Something is there but it is not a readable file (a directory,
        # say): that is corruption to flag, not a missing file.
        return limits, path.exists()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) - set(SYSTEM_LIMITS_DEFAULT):
            return limits, True
        for field in ("daily_usd", "monthly_usd", "kaggle_quota_hours"):
            value = raw.get(field)
            if value is not None and (isinstance(value, bool)
                                      or not isinstance(value, (int, float))
                                      or not math.isfinite(value) or value < 0):
                return limits, True
            limits[field] = None if value is None else float(value)
        if limits["kaggle_quota_hours"] is not None \
                and not 0 < limits["kaggle_quota_hours"] <= MAX_KAGGLE_QUOTA_HOURS:
            return limits, True
        warn = raw.get("warn_pct", SYSTEM_LIMITS_DEFAULT["warn_pct"])
        if isinstance(warn, bool) or not isinstance(warn, (int, float)) \
                or not math.isfinite(warn) or not 0 <= warn <= 100:
            return limits, True
        limits["warn_pct"] = float(warn)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return dict(SYSTEM_LIMITS_DEFAULT), True
    return limits, False


def _pct(used: float | None, cap: float | None) -> float | None:
    """A progress percentage (1 decimal), or None when it cannot be drawn:
    no usage figure, no cap, or a zero cap (a zero cap is a hard stop, not
    a bar — see ``at_warn`` in :func:`system_progress`)."""
    if used is None or cap is None or cap <= 0:
        return None
    return round(used / cap * 100, 1)


def system_progress(ctx: Any, config: Any, system: dict[str, Any]) -> dict[str, Any]:
    """The two progress bars for the system-wide block, from the same
    sources the Monitor/Overview pages use.

    Month spend sums ``SpendLedger.spent`` over relay workers; Kaggle use
    sums journal ``gateway`` ``run_s`` over pull workers with a launch in
    the last 7 days. Either figure is None when its source cannot be read
    (a missing ledger/journal is not an error — the bars just stay empty)."""
    now = ctx.clock()
    spend_month: float | None = None
    try:
        ledger = ctx.ledger()
        if ledger is not None:
            total = 0.0
            for provider in config.providers:
                if provider.relay is None:
                    continue
                try:
                    total += ledger.spent(provider.effective_worker_id, now)[1]
                except Exception:
                    continue
            spend_month = round(total, 4)
    except Exception:
        spend_month = None
    kaggle_used: float | None = None
    try:
        journal = ctx.journal()
        records = journal.read("gateway") if journal is not None else []
        kaggle_ids = {p.effective_worker_id for p in config.providers
                      if p.adapter == "pull" and p.launch is not None}
        since = now - _KAGGLE_WEEK_SECONDS
        used_s = 0.0
        for record in records:
            if not isinstance(record, dict) or record.get("worker") not in kaggle_ids:
                continue
            ts = record.get("ts")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool) \
                    and (not math.isfinite(ts) or ts < since):
                continue
            run_s = record.get("run_s")
            if isinstance(run_s, (int, float)) and not isinstance(run_s, bool) \
                    and math.isfinite(run_s):
                used_s += float(run_s)
        kaggle_used = round(used_s / 3600, 2)
    except Exception:
        kaggle_used = None
    month_pct = _pct(spend_month, system["monthly_usd"])
    kaggle_pct = _pct(kaggle_used, system["kaggle_quota_hours"])
    warn = system["warn_pct"]
    # warn=0 means "warn as soon as anything is spent": a 0% bar with no
    # spend yet is not a warning (same law as needs_decision).
    at_warn = (month_pct is not None and month_pct >= warn
               and (warn > 0 or month_pct > 0)) \
        or (kaggle_pct is not None and kaggle_pct >= warn
            and (warn > 0 or kaggle_pct > 0)) \
        or (system["monthly_usd"] == 0 and spend_month is not None and spend_month > 0) \
        or (system["kaggle_quota_hours"] == 0 and kaggle_used is not None
            and kaggle_used > 0)
    return {"spend_month_usd": spend_month, "monthly_cap_usd": system["monthly_usd"],
            "spend_month_pct": month_pct, "kaggle_used_hours": kaggle_used,
            "kaggle_quota_hours": system["kaggle_quota_hours"], "kaggle_pct_used": kaggle_pct,
            "warn_pct": warn, "at_warn": at_warn}


def system_limits_view(ctx: Any, config: Any) -> dict[str, Any]:
    """The ``system`` + ``progress`` blocks both surfaces report: the
    Settings limits endpoint returns them next to its per-worker rows, and
    the monitor-page payload folds exactly this view in as its ``limits``
    field — one computation, two carriers, identical numbers."""
    system, corrupt = load_system_limits(ctx)
    return {"system": {**system, "corrupt": corrupt},
            "progress": system_progress(ctx, config, system)}
