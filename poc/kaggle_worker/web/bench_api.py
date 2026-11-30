"""The Bench page's back end: bench sets, adding a bench, running one, history.

Mounted by the wave integration (NOT by this module — it must not import
``app.py``): in ``create_app`` (``poc/kaggle_worker/web/app.py``), before the
``/{path:path}`` catch-all, next to the other ``include_router`` calls::

    from .bench_api import create_router as create_bench_router
    app.include_router(create_bench_router(ctx, auth, audit))

Prefix: every route below starts with ``/api/bench/``. No route here
collides with the four bench routes already in ``app.py``
(``/api/bench/history``, ``/api/bench/run``, ``/api/bench/tasks``,
``/api/bench/import``) — this router adds ``/api/bench/sets...`` and
``/api/bench/runs`` only.

What is reused, not re-invented
-------------------------------
* The internal Kite bench is the 24 built-in lead scenarios
  (``bench.SCENARIOS`` — ``L01``–``L24``; the count is read from the code,
  never hard-coded) plus the Kite-authored v1 tasks under
  ``<state>/bench-tasks`` (tasks with no ``terminal_bench`` / ``swe_bench``
  provenance and no ``bench_set`` tag).
* External sets are the v1 tasks the importers already produced:
  Terminal-Bench via ``bench_importers.import_terminal_bench``,
  SWE-bench via ``bench_importers.import_swebench``; task folders are listed
  with ``bench_loader.discover_tasks`` and validated by
  ``bench_standard``. Dataset totals are the published sizes, checked
  2026-11-29: Terminal-Bench 2.0 = 89 tasks, SWE-bench Verified = 500
  instances.
* Scoring is ``bench_criteria`` only (8 axes, overall = unweighted mean,
  Dreyfus 5 levels). Runs are started through ``ops.bench_start`` — the
  same gate the chat and the old web route use — so the Q10 exclusivity
  rule (bench never runs while a task is LEASED; a running bench blocks
  new tasks) is enforced twice: once here (409 with the task list and
  ``/tasks/<id>`` links) and once inside ``bench_start`` itself.

What is NEVER done here (cấm bịa quy đổi)
------------------------------------------
* An external run is reported as exactly one number: ``passed/total`` and
  its percent. It is NEVER turned into 8 axis scores, an overall or a
  Dreyfus level — there is no function in this module (or anywhere in
  Kite) that maps one percent onto eight axes, and none is added here.
* A Kite run reports its axes/overall/level only from the criteria stamp
  the real driver (``cli.write_bench_criteria``) wrote into the run's
  ``results.json``. When the stamp has no overall (e.g. a lead-only run:
  the lead suite declares no axes), the row carries ``axes: null`` plus a
  note — it is not filled in by hand.
* Counts and kinds are always inferred from the uploaded file or the
  downloaded link (zip of task folders / SWE-bench or v1 JSON / Markdown
  ``## <id>`` sections), never typed in by hand. A file/link that yields
  no task is refused with a reason, not registered as an empty bench.

Where the state lives (rewire WAVE 2 — ``bench_store`` is the standard)
------------------------------------------------------------------------
The router keeps NO state in JSON files any more. What used to live in
``<state>/bench/sets.json`` (the custom-set registry) now lives in the
Bench store (``<state>/bench-store.sqlite3``): one ``bench_sets`` row
per custom set (scoring kind ``kite`` / ``external``) plus one
``bench_set_details`` row (format, origin, status, note, imported
task ids, skipped reasons, created at). What used to live in
``<state>/bench/runs.json`` (label -> set index) now lives in
``bench_run_labels`` in the same store, recorded when a run starts.

The three built-in sets (Kite internal, Terminal-Bench, SWE-bench) are
NOT stored rows: their counts are derived live from the code (24 lead
scenarios) and from the task folders on disk, so they can never go
stale. A custom set's stored kind is its SCORING kind (``external``:
its runs report % only — the router never scored a custom set on the
eight axes, and the store forbids axes for an external set); the
response still reports ``kind: "custom"`` for it, so the page's shape
is unchanged.

Migration: opening the store runs :func:`migrate_legacy_files` once —
it copies any ``sets.json`` / ``runs.json`` left by the old router into
the store, idempotently (a set/label already in the store is skipped,
never overwritten). The old files are left untouched, never written
again, and never read for anything but that migration.

Scores are NOT copied into the store's ``bench_runs`` table: a run's
scores live in its ``results.json`` (written by the driver) and are
read from there every time, so a criteria stamp is never duplicated
into a second store that could drift from it. (A Kite run without a
stamp has no axes at all, and ``bench_runs`` cannot represent it — a
Kite row there requires the full eight axes.) The store's scored-run
table stays available for runs recorded with known scores; this router
only uses it through the set/label tables above.

Known limitation (chưa làm, cần đề xuất riêng)
----------------------------------------------
``KiteOps.bench_start`` only forwards ``--bench-root`` to the CLI for
networked (allowlist) runs; an offline run always uses the default
``<state>/bench-tasks`` root, i.e. it executes every v1 task there, not
just the set whose button was pressed. This router therefore attributes
results to sets at READ time (each task outcome is mapped to its set by
provenance / ``bench_set`` tag / run label in the store) instead of
isolating the run at RUN time. The reported per-set numbers are exact;
the run just does more work than the one set. A one-line fix in
``bench_start`` (forward ``--bench-root`` whenever it is given) would
make runs per-set — proposed, not done here, because
``mcp_server.py`` is outside this lane's scope.

Runner reality: nothing here runs a model. A run is started detached by
``ops.bench_start`` and needs a live gateway + worker (Kaggle/RunPod);
in this environment no runner was available, so the run path is covered
by tests with a fake ``ops`` and is marked "chưa kiểm trên runner thật"
in the report.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel

import yaml

from .. import bench_criteria as bc
from .. import bench_importers as bi
from .. import bench_loader
from .. import bench_stats
from . import bench_store as bs

# --- bench sets ----------------------------------------------------------------

SET_KITE = "kite"
SET_TERMINAL_BENCH = "terminal-bench"
SET_SWE_BENCH = "swe-bench"
BUILTIN_SETS = (SET_KITE, SET_TERMINAL_BENCH, SET_SWE_BENCH)

# Published dataset sizes (checked 2026-11-29 against the Terminal-Bench 2.0
# paper — 89 tasks — and the SWE-bench Verified set — 500 instances).
# These are the sizes of the upstream datasets, NOT how many Kite has
# imported; the imported count comes from disk and is reported next to them.
DATASET_TOTALS = {SET_TERMINAL_BENCH: 89, SET_SWE_BENCH: 500}

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
DOWNLOAD_TIMEOUT = 30.0
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
DEFAULT_AGENT_TIMEOUT = 360.0
DEFAULT_TEST_TIMEOUT = 60.0

# Legacy files (migration source ONLY — the router never writes them
# any more; see migrate_legacy_files). The old router kept the custom-set
# registry in <state>/bench/sets.json and the label -> set index in
# <state>/bench/runs.json; both now live in the Bench store.
LEGACY_REGISTRY_FILE = "sets.json"
LEGACY_RUN_INDEX_FILE = "runs.json"
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class RunIn(BaseModel):
    """Start one bench set. ``model``/``worker`` empty = the runner's defaults."""

    worker: str = ""
    model: str = ""
    label: str = ""
    network_hosts: list[str] = []
    network_ack: bool = False


# --- small pure helpers ---------------------------------------------------------

def slugify_set_id(name: str) -> str:
    """A registry id from a file name or a typed name: ASCII slug, or ``bench``."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip(".-")[:80]
    slug = re.sub(r"-{2,}", "-", slug)
    return slug or "bench"


def _bench_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "bench"


def _tasks_root(state_dir: Path) -> Path:
    return Path(state_dir) / "bench-tasks"


def _read_json_list(path: Path) -> list[dict]:
    """A JSON list file, or [] when it is missing/unreadable (a corrupt
    legacy file must not take the page down — the page reports it as empty)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _open_store(state_dir: Path) -> bs.BenchStore:
    """The Bench store for a state dir, migrated from the legacy JSON
    files on first open (idempotent — see :func:`migrate_legacy_files`).

    Callers that open a store this way own it and must close it; the
    router holds one store for its whole lifetime instead (see
    :func:`create_router`).
    """
    store = bs.BenchStore(bs.BenchStore.default_path(state_dir))
    migrate_legacy_files(state_dir, store)
    return store


def migrate_legacy_files(state_dir: Path, store: bs.BenchStore) -> dict:
    """One-time, idempotent migration of the old router's JSON state into
    the store: ``<state>/bench/sets.json`` (custom-set registry) and
    ``<state>/bench/runs.json`` (label -> set index).

    A set/label already in the store is skipped, never overwritten, so
    running this twice (or opening a second store on the same file) is a
    no-op. Malformed entries are skipped, never fatal — a corrupt legacy
    file must not take the page down. The old files are left untouched:
    they are never written again, and nothing but this function reads
    them. Returns ``{"sets": n, "labels": n}`` migrated by this call.
    """
    state_dir = Path(state_dir)
    migrated_sets = 0
    for entry in _read_json_list(_bench_dir(state_dir) / LEGACY_REGISTRY_FILE):
        if not isinstance(entry, dict):
            continue
        set_id = entry.get("id")
        name = entry.get("name")
        if not isinstance(set_id, str) or not set_id.strip() \
                or not isinstance(name, str) or not name.strip():
            continue
        set_id = set_id.strip()
        task_ids = entry.get("task_ids") or []
        if not isinstance(task_ids, list):
            task_ids = []
        task_count = entry.get("task_count")
        if not isinstance(task_count, int) or isinstance(task_count, bool) or task_count < 0:
            task_count = len([t for t in task_ids if isinstance(t, str)])
        origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
        origin_type = origin.get("type") if isinstance(origin.get("type"), str) else ""
        origin_url = origin.get("url") if isinstance(origin.get("url"), str) else ""
        origin_filename = origin.get("filename") if isinstance(origin.get("filename"), str) else ""
        source = origin_url if origin_type == "link" and origin_url else origin_filename
        created_at = entry.get("created_at") if isinstance(entry.get("created_at"), str) else ""
        added_at = created_at[:10] if len(created_at) >= 10 and created_at[4] == "-" \
            else time.strftime("%Y-%m-%d")
        skipped = entry.get("skipped") or []
        if not isinstance(skipped, list):
            skipped = []
        status = entry.get("status") if entry.get("status") in (
            "ready", "partial", "pending_checkout") else "ready"
        note = entry.get("note") if isinstance(entry.get("note"), str) else ""
        if store.get_set(set_id) is None:
            # Scoring kind is always "external" for a user-added set: the
            # old router scored every non-Kite set as % only, and the
            # store forbids axes for an external set — same rule, same data.
            store.add_set(name.strip(), "external", task_count, source=source,
                          added_at=added_at, set_id=set_id)
            migrated_sets += 1
        if store.get_set_detail(set_id) is None:
            store.set_set_detail(
                set_id, format=entry.get("format") if isinstance(entry.get("format"), str) else "",
                origin_type=origin_type, origin_url=origin_url,
                origin_filename=origin_filename, status=status, note=note,
                task_ids=[t for t in task_ids if isinstance(t, str)],
                skipped=[row for row in skipped if isinstance(row, dict)],
                created_at=created_at)
    migrated_labels = 0
    for row in _read_json_list(_bench_dir(state_dir) / LEGACY_RUN_INDEX_FILE):
        if not isinstance(row, dict):
            continue
        label = row.get("label")
        row_set_id = row.get("set_id")
        if not isinstance(label, str) or not label.strip() \
                or not isinstance(row_set_id, str) or not row_set_id.strip():
            continue
        if store.get_run_label(label.strip()) is None:
            store.record_run_label(
                label.strip(), row_set_id.strip(),
                set_name=row.get("set_name") if isinstance(row.get("set_name"), str) else "",
                worker=row.get("worker") if isinstance(row.get("worker"), str) else "",
                model=row.get("model") if isinstance(row.get("model"), str) else "",
                started=row.get("started") if isinstance(row.get("started"), str) else "")
            migrated_labels += 1
    return {"sets": migrated_sets, "labels": migrated_labels}


def _task_source(raw: dict | None, task_id: str) -> str:
    """Which set a task folder belongs to. The importer provenance wins
    over the upload batch: a Terminal-Bench task stays a Terminal-Bench
    task even when it arrived inside a custom set's zip (its scoring
    semantics — % only — follow its format, not the upload). Then the
    ``bench_set`` tag this router writes, then Kite-authored (no
    provenance at all). The store only records which upload brought a
    task in (the set detail's ``task_ids``); it never reassigns a task's
    set."""
    if isinstance(raw, dict):
        if "terminal_bench" in raw:
            return SET_TERMINAL_BENCH
        if "swe_bench" in raw:
            return SET_SWE_BENCH
        tagged = raw.get("bench_set")
        if isinstance(tagged, str) and tagged:
            return tagged
    return SET_KITE


def _raw_task_yaml(task_dir: Path) -> dict | None:
    try:
        raw = yaml.safe_load((task_dir / "task.yaml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _list_task_folders(state_dir: Path) -> list[dict]:
    """Every task folder under ``<state>/bench-tasks`` with its set, in the
    same shape the old ``/api/bench/tasks`` route returns (plus ``set``)."""
    rows: list[dict] = []
    for loaded in bench_loader.discover_tasks(_tasks_root(state_dir)):
        task = loaded.task
        raw = _raw_task_yaml(loaded.task_dir)
        rows.append({
            "id": task.id if task is not None else loaded.task_dir.name,
            "kind": task.kind if task is not None else None,
            "language": task.language if task is not None else None,
            "axes": list(task.axes) if task is not None else [],
            "difficulty": task.difficulty if task is not None else None,
            "source": ("terminal-bench" if raw is not None and "terminal_bench" in raw
                       else "swe-bench" if raw is not None and "swe_bench" in raw
                       else "kite"),
            "set": _task_source(raw, loaded.task_dir.name),
            "ok": loaded.ok,
            "errors": [e.to_dict() for e in loaded.errors],
        })
    return rows


def _count_internal_scenarios() -> int:
    """The internal Kite bench's built-in tasks: the lead scenarios in
    ``bench.py``. Imported lazily — ``bench`` is heavy — and counted from
    the code, so the number follows the code instead of a stale constant."""
    from .. import bench

    return len(bench.SCENARIOS)


# --- bench sets: listing ---------------------------------------------------------

def list_sets(state_dir: Path, store: bs.BenchStore | None = None) -> list[dict]:
    """The Bench page's set list: Kite internal (24 lead scenarios, counted
    from the code) + Terminal-Bench + SWE-bench (imported count from disk,
    dataset total published) + every custom set in the store.

    The response shape is the one the page already reads: a custom set
    still reports ``kind: "custom"`` with ``format`` / ``origin`` /
    ``status`` / ``note`` / ``skipped`` / ``task_ids`` — those fields now
    come from the set's detail row in the store, not from ``sets.json``.
    ``store`` is the router's store when given; otherwise a store is
    opened for this call (and migrated, then closed).
    """
    state_dir = Path(state_dir)
    own_store = store is None
    if own_store:
        store = _open_store(state_dir)
    assert store is not None
    try:
        tasks = _list_task_folders(state_dir)
        by_set: dict[str, list[dict]] = {}
        for row in tasks:
            by_set.setdefault(row["set"], []).append(row)

        def imported(set_id: str) -> int:
            return sum(1 for row in by_set.get(set_id, []) if row["ok"])

        kite_v1 = imported(SET_KITE)
        sets = [{
            "id": SET_KITE,
            "name": "Kite (nội bộ)",
            "kind": "kite",
            "task_count": _count_internal_scenarios(),
            "v1_task_count": kite_v1,
            "imported": kite_v1,
            "dataset_total": None,
            "note": (f"{_count_internal_scenarios()} kịch bản agent trưởng (L01–L24)"
                     + (f" + {kite_v1} bài v1 nội bộ" if kite_v1 else "")
                     + "; chạy đo đủ 8 trục khi bài v1 khai đủ 8 trục"),
            "status": "ready",
        }, {
            "id": SET_TERMINAL_BENCH,
            "name": "Terminal-Bench",
            "kind": "external",
            "task_count": imported(SET_TERMINAL_BENCH),
            "imported": imported(SET_TERMINAL_BENCH),
            "dataset_total": DATASET_TOTALS[SET_TERMINAL_BENCH],
            "note": "Bộ ngoài: chỉ trả % task đúng, không quy ra 8 trục, không cấp Dreyfus",
            "status": "ready",
        }, {
            "id": SET_SWE_BENCH,
            "name": "SWE-bench",
            "kind": "external",
            "task_count": imported(SET_SWE_BENCH),
            "imported": imported(SET_SWE_BENCH),
            "dataset_total": DATASET_TOTALS[SET_SWE_BENCH],
            "note": "Bộ ngoài: chỉ trả % task đúng, không quy ra 8 trục, không cấp Dreyfus",
            "status": "ready",
        }]
        for stored in store.list_sets():
            set_id = stored.id
            if set_id in BUILTIN_SETS:
                continue  # built-ins are computed above, never stored rows
            rows = by_set.get(set_id, [])
            detail = store.get_set_detail(set_id)
            if detail is not None:
                task_ids = list(detail.task_ids)
                origin: dict[str, str] | None = {
                    "type": detail.origin_type or "file",
                    "filename": detail.origin_filename,
                }
                if detail.origin_type == "link":
                    origin["url"] = detail.origin_url
                entry = {
                    "id": set_id,
                    "name": stored.name,
                    "kind": "custom",
                    "task_count": stored.task_count or len(task_ids),
                    "imported": sum(1 for row in rows if row["ok"]),
                    "dataset_total": None,
                    "origin": origin,
                    "format": detail.format or None,
                    "status": detail.status,
                    "note": detail.note,
                    "skipped": [dict(row) for row in detail.skipped],
                    "task_ids": task_ids,
                }
            else:
                # A set added straight into the store (no upload detail):
                # task ids come from the disk tags instead.
                task_ids = [row["id"] for row in rows]
                entry = {
                    "id": set_id,
                    "name": stored.name,
                    "kind": "custom",
                    "task_count": stored.task_count or len(task_ids),
                    "imported": sum(1 for row in rows if row["ok"]),
                    "dataset_total": None,
                    "origin": None,
                    "format": None,
                    "status": "ready",
                    "note": "",
                    "skipped": [],
                    "task_ids": task_ids,
                }
            sets.append(entry)
        return sets
    finally:
        if own_store:
            store.close()


def describe_set(state_dir: Path, set_id: str, store: bs.BenchStore | None = None) -> dict | None:
    """One set with its tasks (detail view). ``None`` for an unknown id."""
    for entry in list_sets(state_dir, store):
        if entry["id"] == set_id:
            tasks = _list_task_folders(state_dir)
            if set_id == SET_KITE:
                from .. import bench

                entry["tasks"] = [{
                    "id": s.id, "kind": "scenario", "axes": [],
                    "difficulty": None, "source": "kite", "set": SET_KITE,
                    "ok": True, "errors": [],
                    "category": s.category, "goal": s.prompt[:200],
                } for s in bench.SCENARIOS] + [t for t in tasks if t["set"] == SET_KITE]
            elif entry.get("kind") == "custom":
                # What this upload brought in (the set detail's task_ids),
                # even when a task's canonical set is an external one by
                # provenance (see _task_source).
                wanted = {str(t) for t in (entry.get("task_ids") or [])}
                by_id = {t["id"]: t for t in tasks}
                entry["tasks"] = [by_id[t] for t in sorted(wanted) if t in by_id] \
                    + [t for t in tasks if t["set"] == set_id and t["id"] not in wanted]
            else:
                entry["tasks"] = [t for t in tasks if t["set"] == set_id]
            return entry
    return None


# --- adding a bench: infer kind + task count from the bytes ----------------------

def sniff_format(data: bytes, filename: str) -> str:
    """``zip`` / ``json`` / ``md`` from the file name first, then the bytes.
    Raises ValueError when nothing fits (a .txt or an unknown blob is
    refused, not guessed into a bench)."""
    name = (filename or "").lower()
    if name.endswith(".zip") or data[:4] == b"PK\x03\x04":
        return "zip"
    if name.endswith((".json", ".jsonl")):
        return "json"
    if name.endswith(".md"):
        return "md"
    stripped = data.lstrip()
    if stripped[:1] in (b"{", b"["):
        return "json"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"không nhận ra định dạng file {filename!r}: không phải zip/json/markdown") from exc
    return "md"


def _parse_json_tasks(text: str) -> tuple[str, list[dict]]:
    """SWE-bench instances or v1 task dicts, from JSON text. Returns
    (``"swe-bench"`` | ``"v1"``, items). Raises ValueError when the text is
    neither shape — the caller reports the reason, it never invents tasks."""
    instances = bi.parse_swebench_instances(text)
    if all(isinstance(item, dict) and item.get("instance_id") for item in instances):
        return "swe-bench", instances
    if all(isinstance(item, dict) and item.get("id") and item.get("goal")
           and item.get("kind") for item in instances):
        return "v1", instances
    raise ValueError("JSON không phải instance SWE-bench (cần instance_id) "
                     "cũng không phải bài v1 (cần id/goal/kind cho mỗi bài)")


def _parse_md_tasks(text: str) -> list[dict]:
    """One scenario task per ``## <id>`` section with a non-empty body.

    The section body is the scenario prompt; the first line is the goal.
    Axes default to ``["Suy luận"]`` — a documented default for a
    scenario task written in Markdown (the TB importer does the same for
    its ``["Coding"]`` default), and the author can change it in the
    written ``task.yaml``. Sections without a body are skipped with a
    reason; a file with no usable section is refused."""
    tasks: list[dict] = []
    current: dict | None = None
    for line in text.splitlines():
        heading = re.match(r"##\s+([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*)$", line)
        if heading:
            if current is not None:
                tasks.append(current)
            current = {"id": heading.group(1), "title": heading.group(2).strip(), "body": []}
        elif current is not None:
            current["body"].append(line)
    if current is not None:
        tasks.append(current)
    out = []
    for section in tasks:
        body = "\n".join(section["body"]).strip()
        if not body:
            continue
        first = next((ln.strip() for ln in body.splitlines() if ln.strip()), section["id"])
        out.append({"id": section["id"], "goal": first[:300],
                    "kind": "scenario", "language": "vi", "axes": ["Suy luận"],
                    "difficulty": "chưa xếp hạng", "timeouts": {"agent": 600, "test": 300},
                    "environment": {}, "scenario": {"prompt": body, "expect": []}})
    return out


def _write_v1_task_folder(dest_root: Path, data: dict, set_id: str) -> tuple[str | None, str | None]:
    """Write one v1 task dict as a folder under ``dest_root`` (``files/``
    and ``tests/`` from the optional ``files``/``tests`` mappings, plus
    the ``bench_set`` tag). Returns ``(task_id, None)`` or
    ``(None, reason)`` — an invalid task is skipped with its validation
    errors, never half-written."""
    from ..bench_standard import load_task_file

    task_id = data.get("id") if isinstance(data.get("id"), str) else None
    if task_id is None or not TASK_ID_RE.match(task_id) or len(task_id) > 128:
        return None, f"id bài không hợp lệ: {task_id!r}"
    dest = Path(dest_root) / task_id
    if dest.exists():
        return None, f"thư mục đích {dest} đã tồn tại (không ghi đè)"
    payload = {k: v for k, v in data.items() if k not in ("files", "tests")}
    payload["bench_set"] = set_id
    try:
        dest.mkdir(parents=True)
        (dest / "task.yaml").write_text(
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
        (dest / "files").mkdir()
        for rel, content in (data.get("files") or {}).items():
            target = dest / "files" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
        for rel, content in (data.get("tests") or {}).items():
            target = dest / "tests" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
        task, errors = load_task_file(dest / "task.yaml")
    except (OSError, ValueError) as exc:
        return None, f"không ghi được bài {task_id!r}: {exc}"
    if task is None:
        import shutil

        shutil.rmtree(dest, ignore_errors=True)
        return None, ("bài {!r} không đạt chuẩn v1: ".format(task_id)
                      + "; ".join(f"{e.field}: {e.message}" for e in errors))
    return task_id, None


def _import_zip(data: bytes, dest_root: Path, set_id: str) -> tuple[list[str], list[dict]]:
    """A zip of task folders. Per folder: a Terminal-Bench folder (has a
    TB ``task.yaml`` with ``instruction``) goes through the TB importer;
    a v1 folder (valid ``task.yaml``) is copied with the ``bench_set``
    tag. Anything else is skipped with a reason. Returns
    ``(imported_ids, skipped)``."""
    import shutil

    imported: list[str] = []
    skipped: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="kite-bench-zip-") as tmp:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                archive.extractall(tmp)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"file zip lỗi: {exc}") from exc
        root = Path(tmp)
        folders = [p for p in sorted(root.iterdir()) if p.is_dir() and (p / "task.yaml").is_file()]
        if not folders:
            # A zip whose task folders sit one level deeper (a top folder).
            subs = [p for p in sorted(root.iterdir()) if p.is_dir()]
            folders = [p for sub in subs for p in sorted(sub.iterdir())
                       if p.is_dir() and (p / "task.yaml").is_file()]
        if not folders:
            raise ValueError("file zip không có thư mục bài nào (cần thư mục con chứa task.yaml)")
        for folder in folders:
            task_id = folder.name
            try:
                raw = yaml.safe_load((folder / "task.yaml").read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                skipped.append({"task_id": task_id, "reason": f"không đọc được task.yaml: {exc}"})
                continue
            if isinstance(raw, dict) and raw.get("instruction"):
                result = bi.import_terminal_bench(folder, dest_root, task_id=task_id)
                if result.ok:
                    imported.append(str(result.task_id))
                else:
                    skipped.append({"task_id": task_id, "reason": result.reason or "import thất bại"})
            elif isinstance(raw, dict) and raw.get("id") and raw.get("goal") and raw.get("kind"):
                dest = Path(dest_root) / task_id
                if dest.exists():
                    skipped.append({"task_id": task_id, "reason": f"thư mục đích {dest} đã tồn tại"})
                    continue
                try:
                    shutil.copytree(folder, dest)
                    tagged = dict(raw)
                    tagged["bench_set"] = set_id
                    (dest / "task.yaml").write_text(
                        yaml.safe_dump(tagged, allow_unicode=True, sort_keys=False), encoding="utf-8")
                except OSError as exc:
                    skipped.append({"task_id": task_id, "reason": f"không chép được thư mục bài: {exc}"})
                    continue
                from ..bench_standard import load_task_file

                task, errors = load_task_file(dest / "task.yaml")
                if task is None:
                    shutil.rmtree(dest, ignore_errors=True)
                    skipped.append({"task_id": task_id,
                                    "reason": "bài không đạt chuẩn v1: "
                                              + "; ".join(f"{e.field}: {e.message}" for e in errors)})
                else:
                    imported.append(task_id)
            else:
                skipped.append({"task_id": task_id,
                                "reason": "task.yaml không phải bài Terminal-Bench (thiếu instruction) "
                                          "cũng không phải bài v1 (thiếu id/goal/kind)"})
    return imported, skipped


def _download(url: str) -> tuple[bytes, str]:
    """Download a bench file from an http(s) link the owner pasted. Size
    capped (no unbounded download), 30 s timeout, http(s) only. Returns
    ``(bytes, filename)``; raises ValueError with a plain reason."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"link phải là http(s), đang là {url!r}")
    request = urllib.request.Request(url, headers={"User-Agent": "Kite-bench/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ValueError(f"file ở link quá lớn (giới hạn {MAX_DOWNLOAD_BYTES // (1 << 20)} MB)")
                chunks.append(chunk)
            data = b"".join(chunks)
    except urllib.error.HTTPError as exc:
        raise ValueError(f"tải link thất bại: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"tải link thất bại: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ValueError("tải link quá lâu (quá 30 giây)") from exc
    filename = Path(urllib.parse.unquote(parsed.path)).name or "bench"
    return data, filename


# --- history: one row per (run, model, set) --------------------------------------

def _wilson_percent(passed: int, total: int) -> tuple[float | None, list[float] | None]:
    """Percent correct + its Wilson 95% interval, in percent. ``None`` with
    no tasks — a rate over zero tasks is not zero, it is unknown."""
    if total <= 0:
        return None, None
    interval = bench_stats.wilson(passed, total)
    percent = bc.round_score(100 * passed / total)
    if interval is None:
        return percent, None
    return percent, [bc.round_score(100 * interval[0]), bc.round_score(100 * interval[1])]


def _results_files(state_dir: Path) -> list[Path]:
    """Every run's ``results.json`` under ``<state>/bench``, oldest first
    (the same order ``bench.history`` uses)."""
    from .. import bench

    bench_dir = _bench_dir(state_dir)
    if not bench_dir.is_dir():
        return []
    paths = sorted(bench_dir.glob("*/results.json"),
                   key=lambda p: (bench.json_started(p), p.parent.name))
    return [p for p in paths if p.is_file()]


def _criteria_records(results: dict) -> dict[str, dict]:
    """``model -> criteria run record`` for one ``results.json`` ({} when the
    run predates the v1 stamp)."""
    records: dict[str, dict] = {}
    for record in (results.get("criteria") or {}).get("runs") or []:
        model = ((record.get("system_config") or {}).get("model") or "")
        if model:
            records[str(model)] = record
    return records


def list_runs(state_dir: Path, store: bs.BenchStore | None = None) -> tuple[list[dict], dict]:
    """History for the Bench page.

    One row per (run folder, model, set). A Kite row carries the 8 axis
    scores, the overall and the Dreyfus level — copied verbatim from the
    run's criteria stamp, never recomputed here. An external row carries
    only ``passed``/``total``/``percent`` (+ Wilson interval): its
    ``axes``/``overall``/``level`` are always ``None`` — a single percent
    is never converted into axes. ``official`` is the official summary
    over every criteria record (same rule as the old history endpoint).

    Per-set attribution: a run started from a set button is attributed
    to exactly that set through the run label in the store
    (``bench_run_labels``) — its outcomes are grouped by provenance /
    ``bench_set`` tag, and only the labelled set's own outcomes count
    for it. A run with no label falls back to grouping its outcomes by
    their own sets. The criteria stamp is NEVER the source of an
    external row: the stamp mixes every v1 task the run executed (an
    offline run executes them all — see the module docstring), so it is
    not any one set's score.
    """
    state_dir = Path(state_dir)
    own_store = store is None
    if own_store:
        store = _open_store(state_dir)
    assert store is not None
    try:
        index = {label.label: label.to_dict() for label in store.list_run_labels()}
        tasks = _list_task_folders(state_dir)
        set_of_task = {row["id"]: row["set"] for row in tasks}
        set_names = {entry["id"]: (entry.get("name") or entry["id"])
                     for entry in list_sets(state_dir, store)}
    finally:
        if own_store:
            store.close()

    rows: list[dict] = []
    all_records: list[dict] = []
    for path in _results_files(state_dir):
        try:
            results = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        folder = path.parent.name
        label = results.get("label") or folder
        started = results.get("started") or ""
        records = _criteria_records(results)
        all_records.extend(records.values())
        indexed = index.get(label) or index.get(folder)
        for model, entry in (results.get("models") or {}).items():
            worker = ((records.get(model) or {}).get("system_config") or {}).get("worker") \
                or (indexed or {}).get("worker")
            v1_outcomes = list(entry.get("v1") or [])
            code_outcomes = list(entry.get("code") or [])
            # External outcomes, grouped by their own set: only the v1
            # tasks belong to a set; the old code tasks (C1-C8) are Kite's.
            by_set: dict[str, list[dict]] = {}
            for outcome in v1_outcomes:
                by_set.setdefault(set_of_task.get(str(outcome.get("id")), "unknown"),
                                  []).append(outcome)
            record = records.get(model)
            overall = (record or {}).get("overall")
            if indexed is not None:
                # A run started from a set button: the row(s) belong to
                # that set. An external set gets % rows only — even when
                # the file carries a criteria stamp (the stamp mixes every
                # v1 task in the run, so it is not this set's score).
                set_id = str(indexed.get("set_id") or "unknown")
                if set_id == SET_KITE:
                    rows.append(_kite_row(folder, label, started, model, worker, record,
                                          v1_outcomes, code_outcomes, set_names))
                else:
                    # Only this set's own outcomes: another set's tasks
                    # that happened to run in the same run are NOT this
                    # set's score (an empty list means the set ran zero
                    # tasks here, not that it inherits the run's total).
                    rows.append(_external_row(folder, label, started, model, worker, set_id,
                                              set_names, by_set.get(set_id, [])))
            elif overall is not None:
                rows.append(_kite_row(folder, label, started, model, worker, record,
                                      v1_outcomes, code_outcomes, set_names))
            elif by_set:
                for set_id, outcomes in sorted(by_set.items()):
                    rows.append(_external_row(folder, label, started, model, worker, set_id,
                                              set_names, outcomes))
            else:
                # A pre-v1 run (old code/lead suites only): Kite's own
                # work, but with no criteria stamp — % only, axes null,
                # and the note says so instead of inventing axes.
                rows.append(_kite_row(folder, label, started, model, worker, None,
                                      v1_outcomes, code_outcomes, set_names,
                                      note="lần chạy cũ (trước chuẩn v1): chỉ có % task đúng, "
                                           "không có điểm trục"))
    official = bc.official_overall(all_records, gate_set="gate-v1")
    return rows, official


def _base_row(folder: str, label: str, started: str, model: str | None, worker: str | None,
              set_id: str, set_names: dict) -> dict:
    return {"folder": folder, "label": label, "started": started, "model": model,
            "worker": worker, "set_id": set_id,
            "set_name": set_names.get(set_id, "không rõ bộ")}


def _external_row(folder: str, label: str, started: str, model: str, worker: str | None,
                  set_id: str, set_names: dict, outcomes: list[dict]) -> dict:
    """An external set's row: name + date + worker + correct/total + %.
    Axes/overall/level are ALWAYS None here — that is the rule, not a
    missing value to fill in later."""
    passed = sum(1 for item in outcomes if item.get("passed"))
    total = len(outcomes)
    percent, ci95 = _wilson_percent(passed, total)
    row = _base_row(folder, label, started, model, worker, set_id, set_names)
    row.update({"kind": "external", "passed": passed, "total": total,
                "percent": percent, "ci95": ci95,
                "tasks": [str(item.get("id")) for item in outcomes],
                "failed": [str(item.get("id")) for item in outcomes if not item.get("passed")],
                "axes": None, "overall": None, "level": None,
                "criteria_version": None, "gate_set": None})
    return row


def _kite_row(folder: str, label: str, started: str, model: str, worker: str | None,
              record: dict | None, v1_outcomes: list[dict], code_outcomes: list[dict],
              set_names: dict, note: str = "") -> dict:
    """A Kite run's row: the raw pass count plus the 8 axes, the overall
    and the Dreyfus level — copied from the criteria stamp when the run
    has one, ``None`` with a note when it has not."""
    outcomes = list(v1_outcomes) + list(code_outcomes)
    passed = sum(1 for item in outcomes if item.get("passed"))
    total = len(outcomes)
    percent, ci95 = _wilson_percent(passed, total)
    row = _base_row(folder, label, started, model, worker, SET_KITE, set_names)
    row.update({"kind": "kite", "passed": passed, "total": total,
                "percent": percent, "ci95": ci95,
                "tasks": [str(item.get("id")) for item in outcomes],
                "failed": [str(item.get("id")) for item in outcomes if not item.get("passed")]})
    if record is None or record.get("overall") is None:
        row.update({"axes": None, "radar": None, "overall": None, "level": None,
                    "level_unstable": None,
                    "criteria_version": (record or {}).get("criteria_version"),
                    "gate_set": (record or {}).get("gate_set"),
                    "note": note or "lần chạy chưa đo đủ 8 trục "
                                    "(cần bài v1 khai đủ 8 trục trong tập gác cổng)"})
    else:
        axes = record.get("axes") or {}
        row.update({"axes": {axis: axes.get(axis) for axis in bc.AXES},
                    "radar": bc.radar_data(axes),
                    "overall": record.get("overall"),
                    "level": record.get("level"),
                    "level_unstable": record.get("level_unstable"),
                    "criteria_version": record.get("criteria_version"),
                    "gate_set": record.get("gate_set"),
                    "note": note})
    return row


# --- Q10 exclusivity gates -------------------------------------------------------

def _leased_tasks(ctx: Any) -> list[dict]:
    """Tasks currently holding the worker (state LEASED in the scheduler
    store) — the same source ``bench_start`` reads, never the gateway's
    ``running_jobs``. [] when the store file does not exist yet."""
    try:
        ops = ctx.ops()
    except Exception:
        return []
    db_path = getattr(ops, "db_path", None)
    if db_path is None or not Path(db_path).is_file():
        return []
    from ..mcp_server import leased_tasks
    from ..store import SQLiteSchedulerStore

    with SQLiteSchedulerStore(Path(db_path)) as store:
        return leased_tasks(store)


def _running_bench(ctx: Any) -> dict | None:
    """The bench run holding the lock right now, or None."""
    from .. import bench

    return bench.running_bench(Path(ctx.state_dir))


# --- the router ------------------------------------------------------------------

def create_router(ctx: Any, auth: Any, audit: Any) -> APIRouter:
    """The Bench router; mounted into ``create_app`` by the wave
    integration (see the module docstring for the mount point).

    The router holds one Bench store for its lifetime (opened here, so
    the legacy JSON migration runs once at startup); every endpoint
    reads/writes sets and run labels through it, never through JSON
    files.
    """
    router = APIRouter()
    store = _open_store(ctx.state_dir)

    @router.get("/api/bench/sets")
    async def bench_sets(request: Request):
        auth(request)
        return {"sets": list_sets(ctx.state_dir, store)}

    @router.get("/api/bench/sets/{set_id}")
    async def bench_set_detail(set_id: str, request: Request):
        auth(request)
        entry = describe_set(ctx.state_dir, set_id, store)
        if entry is None:
            raise HTTPException(404, f"không có bộ bench {set_id!r}")
        return entry

    @router.post("/api/bench/sets", status_code=201)
    async def bench_set_create(request: Request, file: UploadFile | None = File(None),
                               link: str = Form(""), name: str = Form(""),
                               repo_checkout: str = Form(""),
                               agent_timeout: float = Form(DEFAULT_AGENT_TIMEOUT),
                               test_timeout: float = Form(DEFAULT_TEST_TIMEOUT)):
        session = auth(request)
        if bool(file is not None and (file.filename or "")) == bool(link.strip()):
            raise HTTPException(400, "thêm bench bằng đúng một cách: tải file lên HOẶC dán link ngoài")
        if agent_timeout <= 0 or test_timeout <= 0:
            raise HTTPException(400, "timeout phải là số giây dương")
        if file is not None and (file.filename or ""):
            data = await file.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "file quá lớn; tối đa 50 MB")
            filename = file.filename or "bench"
            origin: dict[str, Any] = {"type": "file", "filename": filename}
        else:
            try:
                data, filename = await asyncio.to_thread(_download, link.strip())
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            origin = {"type": "link", "url": link.strip(), "filename": filename}
        try:
            fmt = sniff_format(data, filename)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        taken = {s.id for s in store.list_sets()} | set(BUILTIN_SETS)
        set_id = slugify_set_id(name or Path(filename).stem)
        base, suffix = set_id, 2
        while set_id in taken:
            set_id = f"{base}-{suffix}"
            suffix += 1
        dest_root = _tasks_root(ctx.state_dir)
        dest_root.mkdir(parents=True, exist_ok=True)
        imported: list[str] = []
        skipped: list[dict] = []
        status = "ready"
        note = ""
        try:
            if fmt == "zip":
                imported, skipped = _import_zip(data, dest_root, set_id)
                task_count = len(imported) + len(skipped)
                if not imported:
                    raise ValueError("file zip không nhập được bài nào: "
                                     + "; ".join(s.get("reason", "") for s in skipped))
            elif fmt == "json":
                try:
                    shape, items = _parse_json_tasks(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as exc:
                    raise HTTPException(400, str(exc)) from exc
                task_count = len(items)
                if shape == "swe-bench":
                    checkout = Path(repo_checkout).expanduser() if repo_checkout.strip() else None
                    if checkout is None:
                        status = "pending_checkout"
                        note = ("đã nhận {} instance SWE-bench nhưng chưa nhập được: cần đường dẫn "
                                "checkout của repo ở base_commit để giải test_patch thành file test "
                                "(xem import_swebench)").format(len(items))
                        imported = []
                        skipped = [{"task_id": str(item.get("instance_id")),
                                    "reason": "chưa có repo_checkout"} for item in items]
                    else:
                        if not checkout.is_dir():
                            raise HTTPException(400, f"repo_checkout {checkout} không phải thư mục")
                        for item in items:
                            result = bi.import_swebench(
                                item, dest_root,
                                timeouts={"agent": agent_timeout, "test": test_timeout},
                                repo_checkout=checkout)
                            if result.ok:
                                imported.append(str(result.task_id))
                            else:
                                skipped.append({"task_id": str(item.get("instance_id")),
                                                "reason": result.reason or "import thất bại"})
                        if not imported:
                            raise ValueError("không nhập được instance SWE-bench nào: "
                                             + "; ".join(s.get("reason", "") for s in skipped))
                else:
                    for item in items:
                        task_id, reason = _write_v1_task_folder(dest_root, item, set_id)
                        if task_id is not None:
                            imported.append(task_id)
                        else:
                            skipped.append({"task_id": str(item.get("id")), "reason": reason or "?"})
                    if not imported:
                        raise ValueError("không ghi được bài v1 nào: "
                                         + "; ".join(s.get("reason", "") for s in skipped))
            else:  # md
                try:
                    items = _parse_md_tasks(data.decode("utf-8"))
                except UnicodeDecodeError as exc:
                    raise HTTPException(400, f"file .md không phải UTF-8: {exc}") from exc
                task_count = len(items)
                if not items:
                    raise HTTPException(400, "file .md không có mục ## <id> nào có nội dung "
                                             "(mỗi bài là một mục ##, thân mục là đề bài)")
                for item in items:
                    task_id, reason = _write_v1_task_folder(dest_root, item, set_id)
                    if task_id is not None:
                        imported.append(task_id)
                    else:
                        skipped.append({"task_id": str(item.get("id")), "reason": reason or "?"})
                if not imported:
                    raise ValueError("không ghi được bài nào từ file .md: "
                                     + "; ".join(s.get("reason", "") for s in skipped))
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if status == "ready" and skipped and imported:
            status = "partial"
        entry = {"id": set_id, "name": (name.strip() or Path(filename).stem),
                 "kind": "custom", "format": fmt, "origin": origin,
                 "task_count": task_count, "imported": len(imported),
                 "task_ids": imported, "skipped": skipped,
                 "status": status, "note": note,
                 "created_at": time.strftime("%Y-%m-%d %H:%M")}
        # Sets + runs go through the store now: the set row (scoring kind
        # "external" — a custom set's runs report % only) plus its detail
        # row (format/origin/status/note/task ids/skipped). No JSON file
        # is written any more.
        source = origin.get("url") if origin.get("type") == "link" else origin.get("filename", "")
        store.add_set(entry["name"], "external", task_count, source=source or "",
                      added_at=entry["created_at"][:10], set_id=set_id)
        store.set_set_detail(set_id, format=fmt,
                             origin_type=origin.get("type", ""),
                             origin_url=origin.get("url", ""),
                             origin_filename=origin.get("filename", ""),
                             status=status, note=note, task_ids=imported,
                             skipped=skipped, created_at=entry["created_at"])
        audit(session, "bench_set_create", set_id, True,
              {"format": fmt, "task_count": task_count, "imported": len(imported)})
        return entry

    @router.post("/api/bench/sets/{set_id}/run")
    async def bench_set_run(set_id: str, body: RunIn, request: Request):
        session = auth(request)
        entry = next((s for s in list_sets(ctx.state_dir, store) if s["id"] == set_id), None)
        if entry is None:
            raise HTTPException(404, f"không có bộ bench {set_id!r}")
        if entry.get("status") == "pending_checkout":
            raise HTTPException(409, "bộ bench này chưa nhập được (đang chờ repo_checkout "
                                     "để giải test_patch); nhập xong mới chạy được")
        if not entry.get("task_count"):
            raise HTTPException(409, "bộ bench này chưa có bài nào nên không chạy được")
        # Q10, forward gate: no bench while a task holds the worker.
        leased = await asyncio.to_thread(_leased_tasks, ctx)
        if leased:
            from ..mcp_server import leased_tasks_text

            raise HTTPException(409, "đang có task chạy ({}): bench giữ GPU nên không đo cùng lúc "
                                     "được. Chờ task xong hoặc hủy rồi đo tiếp".format(
                                         leased_tasks_text(leased)))
        running = await asyncio.to_thread(_running_bench, ctx)
        if running is not None:
            raise HTTPException(409, "đang có một lần đo chạy ({}): chờ nó xong rồi đo tiếp".format(
                running.get("label") or running.get("out")))
        # The old suites are only the carrier: the set's own tasks always
        # run as v1 tasks. ``lead`` for Kite (the 24 scenarios ARE the set);
        # ``speed`` for the rest (the cheapest probe — 2 gateway calls —
        # so the run is the set's tasks plus a speed check, not 24 extra
        # scenarios or 8 extra code tasks).
        suites = "lead" if set_id == SET_KITE else "speed"
        label = (body.label or f"{set_id}-{time.strftime('%Y%m%d-%H%M')}").strip()
        ops = ctx.ops()
        if not hasattr(ops, "bench_start"):
            raise HTTPException(501, "ops chưa có bench_start nên chưa chạy bench được")
        try:
            result = await ops.logged(
                "bench_start", ops.bench_start, True, label, suites, body.model,
                "", "", 0, body.worker, network_hosts=body.network_hosts,
                network_ack=body.network_ack)
        except Exception as exc:  # KiteToolError (or a race on the gates above)
            from ..mcp_server import KiteToolError

            if isinstance(exc, KiteToolError):
                raise HTTPException(409, str(exc)) from exc
            raise
        folder = Path(str((result or {}).get("out") or "")).name or label
        # The run label is the attribution: this run's outcomes belong to
        # this set only (see list_runs). Recorded in the store, not in
        # runs.json — the store is idempotent by label, so a retry that
        # restarts the same label never attributes it twice.
        store.record_run_label(folder, set_id, set_name=entry.get("name") or set_id,
                               worker=body.worker, model=body.model,
                               started=time.strftime("%Y-%m-%d %H:%M"))
        audit(session, "bench_run", set_id, True,
              {"label": folder, "suites": suites, "model": body.model, "worker": body.worker})
        return {**(result or {}), "set_id": set_id, "set_name": entry.get("name") or set_id,
                "label": folder, "suites": suites,
                "note": ("lần đo chạy nền qua ops.bench_start; kết quả ở <state>/bench/<label>. "
                         "Chưa kiểm trên runner thật trong môi trường này.")}

    @router.get("/api/bench/runs")
    async def bench_runs(request: Request):
        auth(request)
        rows, official = await asyncio.to_thread(list_runs, ctx.state_dir, store)
        return {"runs": rows, "official": official}

    return router
