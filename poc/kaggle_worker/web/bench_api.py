"""The Bench page's back end: bench sets, adding a bench, running one, history.

Mounted by the wave integration (NOT by this module — it must not import
``app.py``): in ``create_app`` (``poc/kaggle_worker/web/app.py``), before the
``/{path:path}`` catch-all, next to the other ``include_router`` calls::

    from .bench_api import create_router as create_bench_router
    app.include_router(create_bench_router(ctx, auth, audit))

Prefix: every route below starts with ``/api/bench/``. No route here
collides with the four bench routes already in ``app.py``
(``/api/bench/history``, ``/api/bench/run``, ``/api/bench/tasks``,
``/api/bench/import``) — this router adds ``/api/bench/sets...``
(including ``POST /api/bench/sets/{id}/checkout``, which completes a
``pending_checkout`` SWE set by applying the axis declaration stored
at import time, and ``DELETE /api/bench/sets/{id}``, which deletes a
user-added set with its task folders and run history — the three
built-in sets refuse with 409), ``/api/bench/runs`` and
``/api/bench/levels`` only. ``/api/bench/levels``
is the single source for the five Dreyfus levels (thresholds read from
``bench_criteria.LEVELS`` via ``bench_store.dreyfus_levels``), so the
page's five-box selector never hard-codes a threshold.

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
  ``results.json`` — and only after the stamp passes the same
  anti-fabrication gate the store applies to a recorded run
  (:func:`validate_stamp_record`): a v2 stamp must carry
  ``axes_counts`` reproducing its axis scores exactly (the counts are
  the ground truth); the displayed/official overall is recomputed
  exactly from those counts while the stamp's stored overall is kept
  only as the historical field ``stored_overall`` — refused only
  when it deviates from the exact recomputation by more than 0.1
  (beyond the float ``.x5``-boundary rounding error of pre-fix
  stamps), never for a rounding deviation alone; every score must
  lie in [0, 100]; a stamp whose ``criteria_version`` is not a known
  ``"v1"``/``"v2"`` (exact spelling) is unknown-version, never read as
  v2. A stamp that fails the gate is refused: its row shows no scores
  (``stamp_error`` says why, a warning is logged), it never joins the
  official overall, and it never takes the rest of the history down
  with it. A v1 stamp keeps its v1 numbers verbatim (no recomputation
  under v2), range-checked so it cannot crash the page. When the stamp
  has no overall (e.g. a lead-only run: the lead suite declares no
  axes), the row carries ``axes: null`` plus a note — it is not filled
  in by hand.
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
import copy
import hashlib
import http.client
import io
import ipaddress
import json
import logging
import math
import re
import shutil
import socket
import stat
from decimal import Decimal
from fractions import Fraction
import tempfile
import threading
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

logger = logging.getLogger(__name__)

# --- bench sets ----------------------------------------------------------------

SET_KITE = "kite"
SET_TERMINAL_BENCH = "terminal-bench"
SET_SWE_BENCH = "swe-bench"
BUILTIN_SETS = (SET_KITE, SET_TERMINAL_BENCH, SET_SWE_BENCH)

# Published dataset sizes (checked 2026-11-29 against the Terminal-Bench 2.0
# paper — 89 tasks — and the SWE-bench Verified set — 500 instances).
# These are the sizes of the upstream datasets, NOT how many Kite has
# imported; the imported count comes from disk and is reported next to them.
# In the set-list contract they travel as ``source_total`` (with
# ``source_name`` naming the upstream set), never as the loaded count:
# ``task_count_loaded`` is the only "tasks that can run now" number.
DATASET_TOTALS = {SET_TERMINAL_BENCH: 89, SET_SWE_BENCH: 500}
SOURCE_NAMES = {SET_TERMINAL_BENCH: "Terminal-Bench 2.0",
                SET_SWE_BENCH: "SWE-bench Verified"}

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
DOWNLOAD_TIMEOUT = 30.0
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
# Zip extraction caps (V5-10): the upload cap bounds the COMPRESSED
# bytes, so extraction needs its own bounds or a small zip bomb
# expands without limit. A full Terminal-Bench set (89 tasks) is a
# few hundred small files — these caps sit far above it.
MAX_ZIP_MEMBERS = 5000
MAX_ZIP_MEMBER_BYTES = 50 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 200 * 1024 * 1024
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


class CheckoutIn(BaseModel):
    """Complete a ``pending_checkout`` SWE set with its repo checkout.

    Only the checkout path is new input: the instances and the
    primary-axis declaration were stored on the set at import time
    and are applied as stored — nothing declared then is re-entered.
    """

    repo_checkout: str = ""


# --- small pure helpers ---------------------------------------------------------

def slugify_set_id(name: str) -> str:
    """A registry id from a file name or a typed name: ASCII slug, or ``bench``."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip(".-")[:80]
    slug = re.sub(r"-{2,}", "-", slug)
    return slug or "bench"


def _redact_url_credentials(url: str) -> str:
    """A URL with any userinfo stripped: ``http://user:pass@host/x`` ->
    ``http://host/x``. A link the owner pasted may carry credentials for a
    private file host; the stored origin and every error message carry the
    redacted form only, so no password ever lands in a response or in the
    store. The download itself still uses the original URL."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return url
    if "@" not in parsed.netloc:
        return url
    # Cut the userinfo off the netloc as text (no hostname/port parsing,
    # so an IPv6 host or a bad port cannot raise here) and keep the rest
    # of the URL byte-for-byte.
    return urllib.parse.urlunparse(
        parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[1]))


def _redact_url_in_text(url: str, text: str) -> str:
    """``text`` (an error message) with ``url``'s credentials removed: the
    full URL becomes its redacted form and a bare password echo becomes
    ``***`` — a transport error must never carry the pasted link's password."""
    redacted = text.replace(url, _redact_url_credentials(url))
    try:
        password = urllib.parse.urlparse(url).password
    except ValueError:
        password = None
    if password:
        redacted = redacted.replace(password, "***").replace(
            urllib.parse.unquote(password), "***")
    return redacted


def _bench_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "bench"


def _remove_task_folders(dest_root: Path, task_ids: list[str]) -> None:
    """Xóa các thư mục bài vừa nhập khi ghi kho thất bại: thư mục mang tag
    của một bộ không tồn tại trong kho sẽ chạy lén trong lần bench sau
    (bench_start quét mọi bài v1 trên đĩa) mà danh sách không hề hiện —
    create==list==disk==detail phải khớp cả khi hỏng giữa chừng."""
    for task_id in task_ids:
        shutil.rmtree(Path(dest_root) / str(task_id), ignore_errors=True)


def _set_task_ids_on_disk(state_dir: Path, set_id: str, store: bs.BenchStore) -> list[str]:
    """The task folders a custom set owns on disk: the ids its upload
    brought in (the detail's ``task_ids``) union the folders carrying
    its ``bench_set`` tag — the same membership :func:`list_sets` and
    :func:`describe_set` use, so deleting a set removes exactly the
    tasks its card and detail claimed (a claimed folder broken on disk
    is in ``task_ids`` even when the loader no longer discovers it).
    Folders are collected by folder NAME as well as by task id: a
    folder renamed by hand still carries the tag in its task.yaml,
    and the name is what removal needs."""
    ids = {row["id"] for row in _list_task_folders(state_dir) if row["set"] == set_id}
    root = _tasks_root(state_dir)
    if root.is_dir():
        for folder in root.iterdir():
            if folder.is_dir() and _task_source(_raw_task_yaml(folder), folder.name) == set_id:
                ids.add(folder.name)
    detail = store.get_set_detail(set_id)
    if detail is not None:
        ids |= {str(task_id) for task_id in detail.task_ids}
    return sorted(ids)


def _run_folders_for_set(state_dir: Path, store: bs.BenchStore, set_id: str,
                         task_ids: list[str]) -> list[Path]:
    """Result folders that are this set's run history.

    A folder is the set's history when (a) its run label (folder name
    or ``results.json`` label — the attribution :func:`list_runs`
    uses) belongs to this set, or (b) it has no label and no criteria
    stamp and every v1 outcome in it is one of this set's tasks: such
    a folder measures only this set, so it is this set's history even
    though no button recorded a label for it. A stamped folder is a
    Kite run and a mixed folder carries other sets' history — neither
    is ever claimed here. A labelled folder without a
    ``results.json`` yet (a started run that never finished) is the
    set's too.
    """
    index = {label.label: label for label in store.list_run_labels()}
    labels = {label for label, row in index.items() if row.set_id == set_id}
    task_id_set = set(task_ids)
    folders: list[Path] = []
    for path in _results_files(state_dir):
        try:
            results = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            results = {}
        if not isinstance(results, dict):
            results = {}
        raw_label = results.get("label")
        file_label = raw_label if isinstance(raw_label, str) and raw_label else path.parent.name
        indexed = index.get(file_label) or index.get(path.parent.name)
        if indexed is not None:
            if indexed.set_id == set_id:
                folders.append(path.parent)
            continue
        if criteria_records(results):
            continue  # a stamped run is Kite's, never a custom set's history
        models = results.get("models")
        outcome_ids: list[str] = []
        if isinstance(models, dict):
            for entry in models.values():
                if not isinstance(entry, dict):
                    continue
                raw = entry.get("v1")
                if isinstance(raw, list):
                    outcome_ids += [str(item.get("id")) for item in raw
                                    if isinstance(item, dict)]
        if outcome_ids and all(task_id in task_id_set for task_id in outcome_ids):
            folders.append(path.parent)
    bench_dir = _bench_dir(state_dir)
    for label in sorted(labels):
        # A label is a folder name recorded at run start; never let a
        # corrupt label escape the bench dir.
        if not label or "/" in label or "\\" in label or label in (".", ".."):
            continue
        folder = bench_dir / label
        if folder.is_dir() and folder not in folders:
            folders.append(folder)
    return folders


def _remove_set_disk(state_dir: Path, task_ids: list[str],
                     run_folders: list[Path]) -> tuple[int, int]:
    """Remove a deleted set's task folders and run folders from disk.

    Returns ``(removed_tasks, removed_runs)``. An ``OSError`` (a
    folder that cannot be removed) propagates: the caller refuses
    the delete with the set row intact, so the delete can be retried
    instead of leaving orphan task folders that the next bench run
    would execute without listing them. A task id that is not a safe
    folder name is skipped, never resolved outside the tasks root.
    """
    removed_tasks = 0
    root = _tasks_root(state_dir)
    for task_id in task_ids:
        # A folder name is a single path component; anything else (a
        # corrupt id carrying a separator) is skipped, never resolved
        # outside the tasks root.
        if not task_id or "/" in task_id or "\\" in task_id or task_id in (".", ".."):
            continue
        folder = root / task_id
        if folder.exists():
            shutil.rmtree(folder)
            removed_tasks += 1
    removed_runs = 0
    for folder in run_folders:
        if folder.is_dir():
            shutil.rmtree(folder)
            removed_runs += 1
    return removed_tasks, removed_runs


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
        origin_url = _redact_url_credentials(origin_url)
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
        from ..bench_standard import load_yaml_capped

        raw = load_yaml_capped((task_dir / "task.yaml").read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        # A corrupt task.yaml on disk is one broken task, never a 500
        # for the whole set list (V5-10).
        return None
    return raw if isinstance(raw, dict) else None


def _task_yaml_digest(task_yaml: Path) -> str | None:
    """Content digest of one ``task.yaml`` (``None`` when unreadable).
    Reading + hashing a few hundred small files costs milliseconds;
    parsing their YAML (twice per task: loader + raw provenance read)
    costs seconds of CPU, so the digest still gates the parse — but
    unlike stat alone it also sees an edit that preserves size and
    mtime (``cp -p`` restoring a copy, an editor keeping timestamps),
    which a stat-only fingerprint would serve stale from cache."""
    try:
        digest = hashlib.blake2b(digest_size=16)
        with task_yaml.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _scan_signature(root: Path) -> tuple:
    """Cheap fingerprint of everything a task-folder scan depends on:
    each task dir's ``task.yaml`` (inode, mtime, size, content digest)
    plus whether ``files/`` / ``tests/`` exist (the layout checks —
    task validity depends on their existence, never their contents).
    The fingerprint gates the YAML parse; the content digest makes it
    identify the bytes the parse would read, not just their stat."""
    try:
        entries = list(root.iterdir())
    except OSError:
        return ()
    signature = []
    for entry in entries:
        if not entry.is_dir():
            continue
        task_yaml = entry / "task.yaml"
        try:
            st = task_yaml.stat()
        except OSError:
            continue
        signature.append((entry.name, st.st_ino, st.st_mtime_ns, st.st_size,
                          _task_yaml_digest(task_yaml),
                          (entry / "files").is_dir(),
                          (entry / "tests").is_dir()))
    return tuple(sorted(signature))


# One scan per on-disk state, shared by every sets/detail call: the
# lock makes concurrent calls single-flight (they wait in their worker
# threads, never on the event loop) instead of each re-parsing every
# task.yaml. Keyed by bench-tasks root so tests with several state
# dirs never see each other's rows.
_TASK_SCAN_LOCK = threading.Lock()
_TASK_SCAN_CACHE: dict[str, tuple[tuple, list[dict]]] = {}


def _list_task_folders(state_dir: Path) -> list[dict]:
    """Every task folder under ``<state>/bench-tasks`` with its set, in the
    same shape the old ``/api/bench/tasks`` route returns (plus ``set``).

    Cached behind :func:`_scan_signature`: while no task folder changed
    on disk the parsed rows are reused, so listing sets (and the
    detail view, which lists again) does not re-parse hundreds of
    task.yamls per request."""
    root = _tasks_root(state_dir)
    key = str(root)
    signature = _scan_signature(root)
    with _TASK_SCAN_LOCK:
        cached = _TASK_SCAN_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            # Deep copy: rows carry nested lists (axes, errors) — a
            # shallow copy would let a caller mutate the cached rows
            # themselves and poison every later list call.
            return copy.deepcopy(cached[1])
        rows = _scan_task_folders(state_dir)
        # Cache only a view of one stable on-disk state: if a folder
        # changed mid-scan the rows may mix two states, so the next
        # call rescans instead of trusting them.
        if _scan_signature(root) == signature:
            _TASK_SCAN_CACHE[key] = (signature, rows)
        return copy.deepcopy(rows)


def _scan_task_folders(state_dir: Path) -> list[dict]:
    """The uncached scan behind :func:`_list_task_folders`: load and
    validate every task folder (one YAML parse per task in the loader,
    one more for the raw provenance read)."""
    rows: list[dict] = []
    for loaded in bench_loader.discover_tasks(_tasks_root(state_dir)):
        task = loaded.task
        raw = _raw_task_yaml(loaded.task_dir)
        rows.append({
            "id": task.id if task is not None else loaded.task_dir.name,
            "kind": task.kind if task is not None else None,
            "language": task.language if task is not None else None,
            # v2: ``axis`` is the ONE primary axis the task scores;
            # ``axes`` keeps the declared list for older readers, and
            # ``migrated_from_axes`` records a multi-axis v1 declaration.
            "axis": task.axis if task is not None else None,
            "axes": list(task.axes) if task is not None else [],
            "migrated_from_axes": (list(task.migrated_from_axes)
                                   if task is not None else []),
            "difficulty": task.difficulty if task is not None else None,
            # Mục tiêu bài (cắt 200 ký tự như kịch bản nội bộ) để danh
            # sách task hiện được bài hỏi gì, không chỉ mã bài.
            "goal": task.goal[:200] if task is not None and task.goal else None,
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

    Task-count contract (V5-2 — số task trung thực): every entry carries
    ``task_count_loaded`` (tasks that can really run now — the number the
    page shows as primary), ``source_name`` / ``source_total`` (the
    upstream set's name and nominal size, ``None`` when there is no
    upstream set: Kite internal), and the legacy fields kept for
    compatibility — ``runnable`` (alias of ``task_count_loaded``),
    ``imported``, ``dataset_total`` (alias of ``source_total`` for the
    built-in external sets) and ``task_count`` (Kite: scenario count,
    also sent as ``scenario_count``; external built-ins: the loaded
    count; custom: the total tasks in the source file at import time,
    i.e. its ``source_total``). A set with nothing loaded reports
    ``task_count_loaded == 0`` even when its upstream set has 89/500
    tasks. Loaded counts are per-set views and must not be summed
    across sets: a Terminal-Bench task imported through a custom set's
    zip counts toward that custom set (membership — the set loaded it,
    and its detail lists it) and toward Terminal-Bench (provenance —
    its scoring semantics); it is one task on disk either way.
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

        ok_ids = {row["id"] for row in tasks if row["ok"]}

        def invalid_count(set_id: str, task_ids: list[str] | None = None) -> int:
            """Tasks of this set the run gate would refuse over: exactly
            the not-ok tasks :func:`describe_set` lists for the set (the
            gate counts those). Built-ins count their not-ok provenance
            rows; a custom set counts its claimed ids that are not ok on
            disk (broken or missing folders) plus its not-ok tagged
            rows. A task skipped at import was never claimed, so it
            never counts here — the set does not claim to run it."""
            if task_ids is None:
                return sum(1 for row in by_set.get(set_id, []) if not row["ok"])
            ids = {str(t) for t in task_ids} \
                | {row["id"] for row in by_set.get(set_id, [])}
            return sum(1 for task_id in ids if task_id not in ok_ids)

        def custom_loaded(set_id: str, task_ids: list[str]) -> int:
            """Tasks a custom set can really run: the ok folders among
            the tasks it loaded (its detail's ``task_ids``) union the
            folders carrying its ``bench_set`` tag — the same membership
            :func:`describe_set` lists. Counting only tagged rows would
            report 0 for a set whose Terminal-Bench/SWE tasks carry
            importer provenance instead of the tag, while the set's own
            detail lists them and its create response counted them as
            imported."""
            ids = {str(t) for t in task_ids} \
                | {row["id"] for row in by_set.get(set_id, [])}
            return sum(1 for task_id in ids if task_id in ok_ids)

        scenarios = _count_internal_scenarios()
        kite_v1 = imported(SET_KITE)
        kite_loaded = scenarios + kite_v1
        tb_loaded = imported(SET_TERMINAL_BENCH)
        swe_loaded = imported(SET_SWE_BENCH)
        # ``task_count_loaded`` (alias cũ: ``runnable``) = số task chạy
        # được THẬT lúc này — số chính trang hiện cho người dùng: Kite =
        # kịch bản nội bộ trong mã + bài v1 hợp lệ trên đĩa; bộ ngoài/tự
        # thêm = bài đã nạp hợp lệ trên đĩa. ``source_total`` (alias cũ:
        # ``dataset_total``) chỉ là cỡ danh nghĩa của bộ gốc (89/500, hay
        # tổng bài trong file của bộ tự thêm) — không được hiện như thể
        # đã có task chạy được.
        sets = [{
            "id": SET_KITE,
            "name": "Kite (nội bộ)",
            "kind": "kite",
            "task_count": scenarios,
            "scenario_count": scenarios,
            "v1_task_count": kite_v1,
            "imported": kite_v1,
            "task_count_loaded": kite_loaded,
            "runnable": kite_loaded,
            "invalid_task_count": invalid_count(SET_KITE),
            "source_name": None,
            "source_total": None,
            "dataset_total": None,
            "note": (f"{scenarios} kịch bản agent trưởng (L01–L24)"
                     + (f" + {kite_v1} bài v1 nội bộ" if kite_v1 else "")
                     + "; chạy đo đủ 8 trục khi bài v1 khai đủ 8 trục"),
            "status": "ready",
        }, {
            "id": SET_TERMINAL_BENCH,
            "name": "Terminal-Bench",
            "kind": "external",
            "task_count": tb_loaded,
            "imported": tb_loaded,
            "task_count_loaded": tb_loaded,
            "runnable": tb_loaded,
            "invalid_task_count": invalid_count(SET_TERMINAL_BENCH),
            "source_name": SOURCE_NAMES[SET_TERMINAL_BENCH],
            "source_total": DATASET_TOTALS[SET_TERMINAL_BENCH],
            "dataset_total": DATASET_TOTALS[SET_TERMINAL_BENCH],
            "note": "Bộ ngoài: chỉ trả % task đúng, không quy ra 8 trục, không cấp Dreyfus",
            "status": "ready",
        }, {
            "id": SET_SWE_BENCH,
            "name": "SWE-bench",
            "kind": "external",
            "task_count": swe_loaded,
            "imported": swe_loaded,
            "task_count_loaded": swe_loaded,
            "runnable": swe_loaded,
            "invalid_task_count": invalid_count(SET_SWE_BENCH),
            "source_name": SOURCE_NAMES[SET_SWE_BENCH],
            "source_total": DATASET_TOTALS[SET_SWE_BENCH],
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
                loaded = custom_loaded(set_id, task_ids)
                source_total = stored.task_count or len(task_ids)
                entry = {
                    "id": set_id,
                    "name": stored.name,
                    "kind": "custom",
                    "task_count": source_total,
                    "imported": loaded,
                    "task_count_loaded": loaded,
                    "runnable": loaded,
                    "invalid_task_count": invalid_count(set_id, task_ids),
                    "source_name": (detail.origin_filename or detail.origin_url
                                    or stored.source or None),
                    "source_total": source_total,
                    "dataset_total": None,
                    "origin": origin,
                    "format": detail.format or None,
                    "status": detail.status,
                    "note": detail.note,
                    "skipped": [dict(row) for row in detail.skipped],
                    "task_ids": task_ids,
                    # The import-time axis declaration stored on the set
                    # (what a pending_checkout completion will apply)
                    # and how many instances still wait for a checkout.
                    "axis_declaration": dict(detail.axis_declaration),
                    "pending_count": len(detail.pending_items),
                }
            else:
                # A set added straight into the store (no upload detail):
                # task ids come from the disk tags instead.
                task_ids = [row["id"] for row in rows]
                loaded = custom_loaded(set_id, task_ids)
                source_total = stored.task_count or len(task_ids)
                entry = {
                    "id": set_id,
                    "name": stored.name,
                    "kind": "custom",
                    "task_count": source_total,
                    "imported": loaded,
                    "task_count_loaded": loaded,
                    "runnable": loaded,
                    "invalid_task_count": invalid_count(set_id, task_ids),
                    "source_name": stored.source or None,
                    "source_total": source_total,
                    "dataset_total": None,
                    "origin": None,
                    "format": None,
                    "status": "ready",
                    "note": "",
                    "skipped": [],
                    "task_ids": task_ids,
                    "axis_declaration": {},
                    "pending_count": 0,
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
                    "id": s.id, "kind": "scenario", "axis": s.axis,
                    "axes": [s.axis], "migrated_from_axes": [],
                    "difficulty": None, "source": "kite", "set": SET_KITE,
                    "ok": True, "errors": [],
                    "category": s.category, "goal": s.prompt[:200],
                } for s in bench.SCENARIOS] + [t for t in tasks if t["set"] == SET_KITE]
            elif entry.get("kind") == "custom":
                # What this upload brought in (the set detail's task_ids),
                # even when a task's canonical set is an external one by
                # provenance (see _task_source). A claimed task that is no
                # longer discoverable on disk (folder or task.yaml deleted)
                # stays listed as a broken task: dropping it silently
                # would let a run measure fewer tasks than the set claims.
                wanted = {str(t) for t in (entry.get("task_ids") or [])}
                by_id = {t["id"]: t for t in tasks}
                claimed: list[dict] = []
                for task_id in sorted(wanted):
                    if task_id in by_id:
                        claimed.append(by_id[task_id])
                    else:
                        claimed.append({
                            "id": task_id, "kind": None, "language": None,
                            "axis": None, "axes": [], "migrated_from_axes": [],
                            "difficulty": None, "source": "kite", "set": set_id,
                            "ok": False,
                            "errors": [{"field": "task.yaml", "code": "missing_file",
                                        "message": "thư mục bài hoặc task.yaml không còn "
                                                   "trên đĩa (bộ đã nạp bài này lúc nhập "
                                                   "nhưng nay không tìm thấy); khôi phục "
                                                   "thư mục bài hoặc nhập lại bộ"}],
                        })
                entry["tasks"] = claimed \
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
    The primary axis defaults to ``"Suy luận"`` — a documented default
    for a scenario task written in Markdown, declared at import time
    (before any run); the author can change it in the written
    ``task.yaml``. A heading with no body is not a task and is not
    counted (it carries no prompt to run); a file with no usable
    section is refused."""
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
                    "kind": "scenario", "language": "vi", "axis": "Suy luận",
                    "difficulty": "chưa xếp hạng", "timeouts": {"agent": 600, "test": 300},
                    "environment": {}, "scenario": {"prompt": body, "expect": []}})
    return out


def _safe_rel_parts(rel: object) -> tuple[str, ...] | None:
    """A ``files``/``tests`` key (or zip member path) as safe relative
    path parts, or ``None`` when it could escape its base directory.

    Both separators split the path, so ``..\\evil`` is caught on any
    platform; absolute paths, drive letters, ``..`` components and
    NUL are refused. Empty and ``.`` components are dropped, so
    ``a//b.py`` normalizes to ``a/b.py`` (the caller detects two keys
    normalizing to the same target)."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    if rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel):
        return None
    parts = tuple(p for p in re.split(r"[/\\]", rel) if p not in ("", "."))
    if not parts or ".." in parts:
        return None
    return parts


def _write_v1_task_folder(dest_root: Path, data: dict, set_id: str) -> tuple[str | None, str | None]:
    """Write one v1 task dict as a folder under ``dest_root`` (``files/``
    and ``tests/`` from the optional ``files``/``tests`` mappings, plus
    the ``bench_set`` tag). Returns ``(task_id, None)`` or
    ``(None, reason)`` — an invalid task is skipped with its validation
    errors, never half-written.

    Everything is checked BEFORE the first write (V5-10): the task
    payload must pass bench validation, and every ``files``/``tests``
    key must be a safe relative path with text content — a key like
    ``../../pwned.txt`` must never become a write outside the task
    folder. A write failure mid-way removes the whole folder, so a
    broken half-task can neither block a retry nor be counted as
    runnable."""
    from ..bench_standard import load_task_file, validate_task_data

    task_id = data.get("id") if isinstance(data.get("id"), str) else None
    if task_id is None or not TASK_ID_RE.match(task_id) or len(task_id) > 128:
        return None, f"id bài không hợp lệ: {task_id!r}"
    payload = {k: v for k, v in data.items() if k not in ("files", "tests")}
    payload["bench_set"] = set_id
    errors = validate_task_data(payload)
    if errors:
        return None, ("bài {!r} không đạt chuẩn v1: ".format(task_id)
                      + "; ".join(f"{e.field}: {e.message}" for e in errors))
    writes: list[tuple[tuple[str, ...], str]] = []
    for field_name in ("files", "tests"):
        mapping = data.get(field_name)
        if mapping is None:
            continue
        if not isinstance(mapping, dict):
            return None, (f"bài {task_id!r}: trường {field_name} phải là mapping "
                          f"đường dẫn -> nội dung text, đang là {type(mapping).__name__}")
        seen_targets: set[tuple[str, ...]] = set()
        for rel, content in mapping.items():
            parts = _safe_rel_parts(rel)
            if parts is None:
                return None, (f"bài {task_id!r}: đường dẫn {field_name} không an toàn: {rel!r} "
                              "(phải tương đối, nằm trong thư mục bài, không chứa '..')")
            if parts in seen_targets:
                return None, (f"bài {task_id!r}: đường dẫn {field_name} trùng nhau sau chuẩn hóa: "
                              f"{'/'.join(parts)!r}")
            seen_targets.add(parts)
            if not isinstance(content, str):
                return None, (f"bài {task_id!r}: nội dung {field_name} {rel!r} phải là chuỗi text, "
                              f"đang là {type(content).__name__}")
            writes.append(((field_name, *parts), content))
    dest = Path(dest_root) / task_id
    if dest.exists():
        return None, f"bài {task_id!r} đã tồn tại (đã có thư mục trên đĩa, không ghi đè)"
    created = False
    try:
        try:
            dest.mkdir(parents=True)
        except FileExistsError:
            # Thư mục xuất hiện giữa kiểm tra và mkdir (hai lần nhập
            # cùng id chạy đua): bài của lần nhập thắng — skip như
            # kiểm tra trên, tuyệt đối không xóa thư mục của nó.
            return None, f"bài {task_id!r} đã tồn tại (đã có thư mục trên đĩa, không ghi đè)"
        created = True
        (dest / "task.yaml").write_text(
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
        (dest / "files").mkdir()
        for parts, content in writes:
            target = dest.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        task, errors = load_task_file(dest / "task.yaml")
    except Exception as exc:
        # Mọi lỗi ghi bất ngờ (kể cả yaml.YAMLError khi dump) đều dọn thư
        # mục vừa tạo và skip có lý do — không 500 cả lần nhập, không
        # nửa bài, không xóa thư mục của lần nhập thắng khi đua.
        if created:
            shutil.rmtree(dest, ignore_errors=True)
        reason = (exc.strerror or str(exc) or type(exc).__name__) \
            if isinstance(exc, OSError) else (str(exc) or type(exc).__name__)
        return None, f"không ghi được bài {task_id!r}: {reason}"
    if task is None:
        shutil.rmtree(dest, ignore_errors=True)
        return None, ("bài {!r} không đạt chuẩn v1: ".format(task_id)
                      + "; ".join(f"{e.field}: {e.message}" for e in errors))
    return task_id, None


def _import_zip(data: bytes, dest_root: Path, set_id: str, *,
                axis: str | None = None,
                axis_by_category: dict[str, str] | None = None,
                par_seconds: float | None = None,
                cost_budget_gpu_minutes: float | None = None,
                cost_budget_usd: float | None = None,
                expected_files: list[str] | None = None,
                lesson_ref: str | None = None) -> tuple[list[str], list[dict], list[dict]]:
    """A zip of task folders. Extraction goes through
    :func:`_extract_zip_safely` (traversal / symlink / duplicate /
    size caps refuse the whole zip with a reason). Per folder: a
    Terminal-Bench folder (has a TB ``task.yaml`` with ``instruction``)
    goes through the TB importer (with the import-time primary-axis
    declaration: ``axis`` / ``axis_by_category`` override the TB
    category/tag map, the other fields supply an overridden axis's
    required field); a v1 folder (valid ``task.yaml``) is copied with
    the ``bench_set`` tag under the id its ``task.yaml`` declares and
    keeps the axis its author declared. Anything else is skipped with
    a reason, and an id already imported from this zip is skipped as
    a duplicate — so the reported counts are the tasks really on
    disk. Returns ``(imported_ids, skipped, import_report)`` where
    ``import_report`` carries one row per imported task —
    ``{task_id, axis, axis_source, warnings}`` — so the set-level
    report lists every task that used the default axis, was downgraded
    for a missing par, or drew another importer warning; skipped rows
    carry the same ``axis`` / ``axis_source`` / ``warnings`` keys when
    the importer reached an axis decision before skipping."""
    imported: list[str] = []
    skipped: list[dict] = []
    report: list[dict] = []
    seen_ids: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="kite-bench-zip-") as tmp:
        root = Path(tmp)
        _extract_zip_safely(data, root)
        # A task folder is any directory holding a task.yaml, at any
        # depth (a zip may wrap its tasks in grouping folders); a
        # candidate nested inside another candidate is part of that
        # task's own files, not a task of its own. A task.yaml at the
        # zip root belongs to no folder and is reported, not guessed.
        candidates = sorted({p.parent for p in root.rglob("task.yaml") if p.is_file()},
                            key=lambda p: (len(p.parts), str(p)))
        folders = [p for p in candidates if p != root
                   and not any(other not in (p, root) and other in p.parents
                               for other in candidates)]
        if (root / "task.yaml").is_file():
            skipped.append({"task_id": "(gốc zip)",
                            "reason": "task.yaml nằm ở gốc zip: mỗi bài cần nằm trong "
                                      "một thư mục con riêng (tên thư mục là id bài)"})
        if not folders:
            if skipped:
                raise ValueError("file zip không nhập được bài nào: " + skipped[0]["reason"])
            raise ValueError("file zip không có thư mục bài nào (cần thư mục con chứa task.yaml)")
        for folder in folders:
            task_id = folder.name
            try:
                from ..bench_standard import load_yaml_capped

                raw = load_yaml_capped((folder / "task.yaml").read_text(encoding="utf-8"))
            except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
                # A broken task.yaml skips its own task with a reason —
                # it must never 500 the whole import (V5-10).
                skipped.append({"task_id": task_id, "reason": f"không đọc được task.yaml: {exc}"})
                continue
            if isinstance(raw, dict) and raw.get("instruction"):
                if task_id in seen_ids:
                    skipped.append({"task_id": task_id,
                                    "reason": f"id bài {task_id!r} trùng với bài đã nhập trong cùng file zip"})
                    continue
                try:
                    result = bi.import_terminal_bench(
                        folder, dest_root, task_id=task_id,
                        axis=axis, axis_by_category=axis_by_category,
                        par_seconds=par_seconds,
                        cost_budget_gpu_minutes=cost_budget_gpu_minutes,
                        cost_budget_usd=cost_budget_usd,
                        expected_files=expected_files, lesson_ref=lesson_ref)
                except Exception as exc:
                    # Importer hỏng bất ngờ giữa chừng (đĩa chớp, lỗi lạ):
                    # bài này skip có lý do như mọi bài hỏng khác — không
                    # 500 cả lần nhập và không để bài đã nhập trước đó
                    # thành mồ côi ngoài sổ (create==list==disk==detail).
                    skipped.append({"task_id": task_id,
                                    "reason": f"import thất bại bất ngờ: {exc}"})
                    continue
                if result.ok:
                    imported.append(str(result.task_id))
                    seen_ids.add(str(result.task_id))
                    report.append({"task_id": str(result.task_id), "axis": result.axis,
                                   "axis_source": result.axis_source,
                                   "warnings": list(result.warnings)})
                else:
                    skipped.append({"task_id": task_id, "reason": result.reason or "import thất bại",
                                    "axis": result.axis, "axis_source": result.axis_source,
                                    "warnings": list(result.warnings)})
            elif isinstance(raw, dict) and raw.get("id") and raw.get("goal") and raw.get("kind"):
                # The task's canonical id is the id its author declared
                # in task.yaml — the folder name is packaging. Importing
                # under the folder name would report one id while the
                # bench loader (and every count) sees another (V5-10).
                canonical = raw["id"] if isinstance(raw["id"], str) else None
                if canonical is None or not TASK_ID_RE.match(canonical) or len(canonical) > 128:
                    skipped.append({"task_id": task_id,
                                    "reason": f"id bài trong task.yaml không hợp lệ: {raw['id']!r}"})
                    continue
                if canonical in seen_ids:
                    skipped.append({"task_id": task_id,
                                    "reason": f"id bài {canonical!r} trùng với bài đã nhập trong cùng file zip"})
                    continue
                dest = Path(dest_root) / canonical
                if dest.exists():
                    skipped.append({"task_id": task_id,
                                    "reason": f"bài {canonical!r} đã tồn tại (đã có thư mục trên đĩa, không ghi đè)"})
                    continue
                try:
                    shutil.copytree(folder, dest)
                    tagged = dict(raw)
                    tagged["bench_set"] = set_id
                    (dest / "task.yaml").write_text(
                        yaml.safe_dump(tagged, allow_unicode=True, sort_keys=False), encoding="utf-8")
                except FileExistsError:
                    # Đích xuất hiện giữa kiểm tra và copytree (hai lần
                    # nhập cùng id chạy đua): bài của lần nhập thắng —
                    # skip như kiểm tra trên, không xóa thư mục của nó.
                    skipped.append({"task_id": task_id,
                                    "reason": f"bài {canonical!r} đã tồn tại (đã có thư mục trên đĩa, không ghi đè)"})
                    continue
                except Exception as exc:
                    shutil.rmtree(dest, ignore_errors=True)
                    reason = (exc.strerror or str(exc) or type(exc).__name__) \
                        if isinstance(exc, OSError) else (str(exc) or type(exc).__name__)
                    skipped.append({"task_id": task_id,
                                    "reason": f"không chép được thư mục bài: {reason}"})
                    continue
                from ..bench_standard import load_task_file

                task, errors = load_task_file(dest / "task.yaml")
                if task is None:
                    shutil.rmtree(dest, ignore_errors=True)
                    skipped.append({"task_id": task_id,
                                    "reason": "bài không đạt chuẩn v1: "
                                              + "; ".join(f"{e.field}: {e.message}" for e in errors)})
                else:
                    imported.append(canonical)
                    seen_ids.add(canonical)
                    report.append({"task_id": canonical, "axis": task.axis or None,
                                   "axis_source": "task_yaml", "warnings": []})
            else:
                skipped.append({"task_id": task_id,
                                "reason": "task.yaml không phải bài Terminal-Bench (thiếu instruction) "
                                          "cũng không phải bài v1 (thiếu id/goal/kind)"})
    return imported, skipped, report


def _extract_zip_safely(data: bytes, root: Path) -> None:
    """Extract a bench zip under ``root`` — and nowhere else (V5-10).

    Every member is checked before anything is written: no absolute
    or ``..`` paths (either separator), no symlink members, no
    duplicate file entries (a silent last-wins overwrite would make
    the imported content ambiguous), and the member count plus the
    declared uncompressed sizes must fit the extraction caps. The
    copy itself streams with byte counting, so a member whose real
    output exceeds its declared size is refused mid-stream instead
    of filling the disk. Raises ``ValueError`` with a plain reason;
    the caller turns it into a 400 and nothing is imported."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"file zip lỗi: {exc}") from exc
    with archive:
        members = archive.infolist()
        if len(members) > MAX_ZIP_MEMBERS:
            raise ValueError(f"file zip có quá nhiều mục ({len(members)}; tối đa {MAX_ZIP_MEMBERS})")
        plan: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
        seen_files: set[tuple[str, ...]] = set()
        declared_total = 0
        for member in members:
            name = member.filename
            if stat.S_ISLNK(member.external_attr >> 16):
                raise ValueError(f"file zip chứa symlink {name!r}: symlink không được phép "
                                 "trong bộ bench (gói file thật thay vì link)")
            parts = _safe_rel_parts(name.rstrip("/"))
            if parts is None:
                raise ValueError(f"file zip chứa đường dẫn không an toàn {name!r}: "
                                 "đường dẫn phải tương đối và nằm trong thư mục giải nén, "
                                 "không chứa '..'")
            if member.is_dir():
                plan.append((member, parts))
                continue
            if parts in seen_files:
                raise ValueError(f"file zip chứa hai mục cùng đường dẫn {'/'.join(parts)!r}: "
                                 "không rõ bản nào là bản thật nên từ chối cả file")
            seen_files.add(parts)
            if member.file_size > MAX_ZIP_MEMBER_BYTES:
                raise ValueError(f"mục {'/'.join(parts)!r} trong zip quá lớn khi giải nén "
                                 f"({member.file_size} byte; tối đa {MAX_ZIP_MEMBER_BYTES} byte)")
            declared_total += member.file_size
            if declared_total > MAX_ZIP_TOTAL_BYTES:
                raise ValueError(f"file zip quá lớn khi giải nén (tổng trên "
                                 f"{MAX_ZIP_TOTAL_BYTES} byte)")
            plan.append((member, parts))
        written_total = 0
        for member, parts in plan:
            target = root.joinpath(*parts)
            try:
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(member) as source, open(target, "wb") as sink:
                    while True:
                        chunk = source.read(1 << 20)
                        if not chunk:
                            break
                        written += len(chunk)
                        written_total += len(chunk)
                        if written > MAX_ZIP_MEMBER_BYTES or written_total > MAX_ZIP_TOTAL_BYTES:
                            raise ValueError(
                                f"mục {'/'.join(parts)!r} trong zip quá lớn khi giải nén "
                                "(kích thước thật vượt giới hạn)")
                        sink.write(chunk)
            except ValueError:
                raise
            except (zipfile.BadZipFile, RuntimeError, OSError, EOFError) as exc:
                raise ValueError(f"file zip lỗi khi giải nén mục {member.filename!r}: {exc}") from exc


def _axis_declaration(axis_text: str, *, par_seconds: float | None,
                      cost_budget_gpu_minutes: float | None,
                      cost_budget_usd: float | None,
                      expected_files: list[str], lesson_ref: str | None,
                      agent_timeout: float, test_timeout: float) -> dict:
    """The import-time primary-axis declaration as stored on a set.

    The axis override text is kept verbatim (its per-category /
    per-repo / per-instance scoping is re-parsed when applied), along
    with the required fields an overridden axis needs and the import
    timeouts — everything a later ``pending_checkout`` completion
    must apply without asking again.
    """
    return {"axis": axis_text.strip(), "par_seconds": par_seconds,
            "cost_budget_gpu_minutes": cost_budget_gpu_minutes,
            "cost_budget_usd": cost_budget_usd,
            "expected_files": list(expected_files),
            "lesson_ref": lesson_ref,
            "agent_timeout": agent_timeout, "test_timeout": test_timeout}


def _declaration_summary(declaration: dict) -> str:
    """A stored declaration in one line, for a pending set's note."""
    parts = []
    axis_text = declaration.get("axis") or ""
    parts.append(f"trục '{axis_text}'" if axis_text
                 else "trục mặc định của importer (Coding)")
    if declaration.get("par_seconds") is not None:
        parts.append(f"par_seconds={declaration['par_seconds']:g}")
    if declaration.get("cost_budget_gpu_minutes") is not None:
        parts.append(f"cost_budget_gpu_minutes={declaration['cost_budget_gpu_minutes']:g}")
    if declaration.get("cost_budget_usd") is not None:
        parts.append(f"cost_budget_usd={declaration['cost_budget_usd']:g}")
    expected = declaration.get("expected_files") or []
    if expected:
        parts.append("expected_files=" + ", ".join(str(p) for p in expected))
    if declaration.get("lesson_ref"):
        parts.append(f"lesson_ref='{declaration['lesson_ref']}'")
    return "; ".join(parts)


def _import_swe_items(items: list[dict], dest_root: Path, *, checkout: Path,
                      agent_timeout: float, test_timeout: float,
                      axis: str | None, axis_by_repo: dict | None,
                      axis_by_instance: dict | None,
                      par_seconds: float | None,
                      cost_budget_gpu_minutes: float | None,
                      cost_budget_usd: float | None,
                      expected_files: list[str] | None,
                      lesson_ref: str | None) -> tuple[list[str], list[dict], list[dict]]:
    """Import SWE-bench instances against a repo checkout, applying one
    primary-axis declaration. Shared by set creation (checkout given
    up front) and by completing a ``pending_checkout`` set (the stored
    declaration applied as-is). Returns ``(imported, skipped,
    import_report)`` in the shapes the create response already uses.
    """
    imported: list[str] = []
    skipped: list[dict] = []
    report: list[dict] = []
    for item in items:
        try:
            result = bi.import_swebench(
                item, dest_root,
                timeouts={"agent": agent_timeout, "test": test_timeout},
                repo_checkout=checkout,
                axis=axis,
                axis_by_repo=axis_by_repo or None,
                axis_by_instance=axis_by_instance or None,
                par_seconds=par_seconds,
                cost_budget_gpu_minutes=cost_budget_gpu_minutes,
                cost_budget_usd=cost_budget_usd,
                expected_files=expected_files or None,
                lesson_ref=lesson_ref)
        except Exception as exc:
            # Như đường TB: importer hỏng bất ngờ giữa chừng thì instance
            # này skip có lý do — không 500 cả lần nhập, không mồ côi.
            skipped.append({"task_id": str(item.get("instance_id")),
                            "reason": f"import thất bại bất ngờ: {exc}"})
            continue
        if result.ok:
            imported.append(str(result.task_id))
            report.append({"task_id": str(result.task_id), "axis": result.axis,
                           "axis_source": result.axis_source,
                           "warnings": list(result.warnings)})
        else:
            skipped.append({"task_id": str(item.get("instance_id")),
                            "reason": result.reason or "import thất bại",
                            "axis": result.axis,
                            "axis_source": result.axis_source,
                            "warnings": list(result.warnings)})
    return imported, skipped, report


def _declaration_timeout(declaration: dict, key: str, default: float) -> float:
    value = declaration.get(key)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return default


_METADATA_HOSTNAMES = {"metadata.google.internal"}

# Every non-public range a pasted bench link must never reach (owner
# decision 05/12: only public addresses may be fetched — the earlier
# loopback/LAN allowance for self-hosting is gone). The explicit list
# names each range for the refusal message; the ipaddress property
# checks in _refuse_private_address back it up for anything the list
# misses.
_BLOCKED_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "0.0.0.0/8",        # "this network" / unspecified source range
    "10.0.0.0/8",       # RFC 1918 private
    "100.64.0.0/10",    # CGNAT shared address space
    "127.0.0.0/8",      # loopback
    "169.254.0.0/16",   # link-local / cloud metadata
    "172.16.0.0/12",    # RFC 1918 private
    "192.0.0.0/24",     # IETF special registry
    "192.0.2.0/24",     # TEST-NET-1 (documentation)
    "192.168.0.0/16",   # RFC 1918 private
    "198.18.0.0/15",    # benchmarking
    "198.51.100.0/24",  # TEST-NET-2 (documentation)
    "203.0.113.0/24",   # TEST-NET-3 (documentation)
    "224.0.0.0/4",      # multicast
    "240.0.0.0/4",      # reserved (incl. 255.255.255.255)
    "::/128",           # unspecified
    "::1/128",          # loopback
    "100::/64",         # discard-only
    "2001:db8::/32",    # documentation
    "fc00::/7",         # unique-local
    "fe80::/10",        # link-local
    "ff00::/8",         # multicast
))


def _blocked_network(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    """The ``_BLOCKED_NETWORKS`` entry containing ``address``, if any."""
    return next((net for net in _BLOCKED_NETWORKS
                 if address.version == net.version and address in net), None)


def _is_non_public(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True when ``address`` itself is not a public address: in a
    blocked range, or link-local / loopback / unspecified / multicast,
    or not globally routable per the IANA special registries."""
    return (_blocked_network(address) is not None
            or address.is_link_local or address.is_loopback
            or address.is_unspecified or address.is_multicast
            or not address.is_global)


_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")


def _embedded_ipv4(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 translation/tunnel form embeds, if any:
    IPv4-mapped (``::ffff:a.b.c.d``), IPv4-translated
    (``::ffff:0:a.b.c.d``), NAT64 well-known and local-use (what DNS64
    synthesizes on IPv6-only networks), 6to4 and Teredo. Such an
    address reaches its embedded IPv4 host, so the embedded address is
    the one to judge."""
    if not isinstance(address, ipaddress.IPv6Address):
        return None
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address in _NAT64_WELL_KNOWN or address in _IPV4_TRANSLATED:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if address in _NAT64_LOCAL_USE:
        # RFC 6052 /48 embedding: IPv4 bits split around the zero
        # "u" octet at bits 64-71.
        value = int(address)
        return ipaddress.IPv4Address(
            (((value >> 64) & 0xFFFF) << 16) | ((value >> 40) & 0xFFFF))
    if address.sixtofour is not None:
        return address.sixtofour
    if address.teredo is not None:
        return address.teredo[1]
    return None


def _refuse_private_address(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    """Raise ValueError (naming the address and its blocked range) when
    ``address`` is not a public address. An IPv6 form embedding an
    IPv4 address is judged by the embedded address, so
    ``::ffff:127.0.0.1`` is refused as ``127.0.0.1`` while a NAT64
    form embedding a public IPv4 (DNS64 on an IPv6-only network)
    stays allowed."""
    embedded = _embedded_ipv4(address)
    if embedded is not None:
        if _is_non_public(embedded):
            network = _blocked_network(embedded)
            detail = f"{address} nhúng địa chỉ {embedded}"
            if network is not None:
                detail += f" thuộc dải {network}"
            raise ValueError(f"link trỏ tới địa chỉ IP nội bộ ({detail}) "
                             "nên không tải — chỉ tải từ địa chỉ công cộng")
        return
    if _is_non_public(address):
        network = _blocked_network(address)
        detail = (f"{address} thuộc dải {network}" if network is not None
                  else str(address))
        raise ValueError(f"link trỏ tới địa chỉ IP nội bộ ({detail}) nên "
                         "không tải — chỉ tải từ địa chỉ công cộng")


def _refuse_private_host(url: str) -> None:
    """Refuse a download URL pointing at any non-public address:
    private (10/8, 172.16/12, 192.168/16, fc00::/7), loopback (127/8,
    ::1), link-local / cloud-metadata (169.254/16, fe80::/10, the GCP
    metadata hostname), unspecified, and every other special-use range
    in ``_BLOCKED_NETWORKS`` — directly or through a redirect hop.
    Kite deploys on EC2, where the metadata range serves instance
    credentials; a pasted bench link must never make the server fetch
    any of these.

    An IP literal in the URL is judged directly, without DNS. A
    hostname is resolved with ``getaddrinfo`` and EVERY returned
    address is judged — one blocked address refuses the link (basic
    DNS-rebinding defence). Numeric host forms (``2130706433``,
    ``0x7f.1``) resolve through ``getaddrinfo`` to the loopback
    address they encode and are refused the same way, and an IPv6
    form embedding an IPv4 address (mapped, translated, NAT64,
    6to4, Teredo) is judged by the embedded address. Resolution
    failure is left to the fetch itself, which reports it as a plain
    download failure.

    Known limitation (TOCTOU): the check resolves the host and the
    fetch resolves it again, so a DNS answer that changes between the
    two (rebinding with a short TTL) can still slip a private address
    past the check. Closing that hole needs connecting to the checked
    IP, which is deliberately out of scope here."""
    host = urllib.parse.urlparse(url).hostname or ""
    if not host:
        return
    if host.lower().rstrip(".") in _METADATA_HOSTNAMES:
        raise ValueError(f"link trỏ tới địa chỉ metadata nội bộ ({host}) "
                         "nên không tải — chỉ tải từ địa chỉ công cộng")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        _refuse_private_address(literal)
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        _refuse_private_address(address)


class _PrivateRefusingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirects face the same private-address refusal as the first URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        _refuse_private_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str) -> tuple[bytes, str]:
    """Download a bench file from an http(s) link the owner pasted. Size
    capped (no unbounded download), 30 s timeout, http(s) only, never a
    non-public address (see _refuse_private_host).
    Returns ``(bytes, filename)``; raises ValueError with a plain reason."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"link phải là http(s), đang là {_redact_url_credentials(url)!r}")
    _refuse_private_host(url)
    opener = urllib.request.build_opener(_PrivateRefusingRedirectHandler)
    request = urllib.request.Request(url, headers={"User-Agent": "Kite-bench/1.0"})
    try:
        with opener.open(request, timeout=DOWNLOAD_TIMEOUT) as response:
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
        raise ValueError(f"tải link thất bại: {_redact_url_in_text(url, str(exc.reason))}") from exc
    except http.client.HTTPException as exc:
        # A malformed-URL / proxy-tunnel failure (InvalidURL carries the raw
        # host, userinfo included) is a plain download failure too — never
        # a raw 500, and never the pasted link's password.
        raise ValueError(f"tải link thất bại: {_redact_url_in_text(url, str(exc))}") from exc
    except TimeoutError as exc:
        raise ValueError("tải link quá lâu (quá 30 giây)") from exc
    except OSError as exc:
        # A transport failure (reset / refused / dropped connection) is a
        # plain 400 like every other download failure — never a raw 500,
        # and the message is credential-redacted, so a credentialed link
        # cannot leak its password through the error either.
        raise ValueError(f"tải link thất bại: {_redact_url_in_text(url, str(exc))}") from exc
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


def criteria_records(results: dict) -> dict[str, dict]:
    """``model -> criteria run record`` for one ``results.json`` ({} when the
    run predates the v1 stamp).

    A malformed criteria block (not a mapping, ``runs`` not a list, a
    record that is not a mapping) yields no record for that entry —
    with a warning logged — instead of crashing the whole history:
    one broken stamp must never take every other run down with it.

    Shared with the legacy ``GET /api/bench/history`` endpoint
    (``app._bench_history_extra``) so both history paths read stamps
    through the same gate.
    """
    records: dict[str, dict] = {}
    criteria = results.get("criteria") if isinstance(results, dict) else None
    runs = criteria.get("runs") if isinstance(criteria, dict) else None
    if not isinstance(runs, list):
        return records
    for record in runs:
        if not isinstance(record, dict):
            logger.warning("bench history: record stamp không phải mapping, bỏ qua: %r",
                           record)
            continue
        config = record.get("system_config")
        model = config.get("model") if isinstance(config, dict) else ""
        if model:
            records[str(model)] = record
    return records


def _stamp_rejected(error: str, *, criteria_version: str | None,
                    gate_set: str | None, stored_overall: float | None = None) -> dict:
    """A refused stamp: no scores survive, the reason travels with it.
    ``stored_overall`` keeps the stamp's own overall as a historical
    field only — it never decides what is displayed or averaged."""
    return {"ok": False, "error": error, "criteria_version": criteria_version,
            "gate_set": gate_set, "axes": None, "axes_counts": None,
            "axes_status": None, "overall": None, "stored_overall": stored_overall,
            "overall_axes": None, "level": None, "level_unstable": None}


def _finite_score(value: object) -> float | None:
    """A stamp score as a float, or ``None`` when it is not a finite
    number inside [0, 100] (a bool is not a score)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    score = float(value)
    if not math.isfinite(score) or not bc.MIN_SCORE <= score <= bc.MAX_SCORE:
        return None
    return score


def validate_stamp_record(record: object) -> dict:
    """Validate one criteria stamp record from a run's ``results.json``.

    Returns a stamp verdict dict — ``{"ok", "error", "criteria_version",
    "gate_set", "axes", "axes_counts", "axes_status", "overall",
    "overall_axes", "level", "level_unstable"}`` — and never raises: a
    broken stamp is a refused stamp, not a crashed history. This is
    the one stamp gate for every history path: ``list_runs`` here and
    the legacy ``GET /api/bench/history`` endpoint
    (``app._bench_history_extra``) both validate through it, so a
    fabricated stamp cannot slip in through the fallback path.

    The gate is the store's anti-fabrication gate applied at read time
    (a stamp is loaded from outside the store, so it must not bypass
    what :meth:`bench_store.BenchStore.record_run` enforces):

    * ``criteria_version`` must be a known ``"v1"``/``"v2"`` (exact
      spelling). Anything else — missing, ``"V2"``, ``"v9"`` — is an
      unknown version: refused, displayed as unknown (``None`` with
      the reason in ``error``), never treated as v2 and never averaged
      into the official overall. A missing/non-string ``gate_set``
      likewise reads as no gate (``None``), so the run cannot join a
      gate-v1 official by default.
    * v2: ``axes_counts`` are the ground truth. The eight axis scores
      must be finite and in [0, 100] (``bench_store.validate_axes``)
      and ``axes_counts`` must be present and reproduce every axis
      score exactly as its pass rate (``validate_axes_counts``, exact
      Fraction arithmetic in ``bench_criteria``) — a true
      counts↔score mismatch is refused. The displayed ``overall``
      (and the overall fed to the official summary) is recomputed
      exactly from the counts; the stamp's stored ``overall`` is kept
      only as the historical field ``stored_overall`` and never
      decides display or official. A stored overall is refused only
      when it deviates from the exact recomputation by more than 0.1
      (or is missing/present against the counts): a deviation of at
      most 0.1 is the float ``.x5``-boundary rounding error of stamps
      written before the exact-arithmetic fix, accepted with the
      exact overall displayed instead. The displayed
      ``axes_status``/``overall_axes``/``level`` are derived from the
      validated counts/exact overall (the stamp's level must match
      its own stored overall). A stamp minted by
      ``build_run_result(axis_scores=...)`` (v2 scores with no counts
      behind them) fails here exactly like a hand-written one.
    * v1: historical numbers stand verbatim — no counts are required
      and nothing is recomputed under v2 — but every score is still
      range-checked, so a corrupt v1 stamp is refused instead of
      crashing the radar or the official summary.
    """
    try:
        return _validate_stamp_record_inner(record)
    except Exception as exc:  # one broken stamp must never crash history
        return _stamp_rejected(
            f"stamp không đọc được: {type(exc).__name__}: {exc}",
            criteria_version=None, gate_set=None)


def _validate_stamp_record_inner(record: object) -> dict:
    if not isinstance(record, dict):
        return _stamp_rejected(
            f"record stamp không phải mapping ({type(record).__name__})",
            criteria_version=None, gate_set=None)
    gate_raw = record.get("gate_set")
    gate = gate_raw.strip() if isinstance(gate_raw, str) and gate_raw.strip() else None
    # The stamp's stored overall, kept as a historical field only: for
    # v2 the displayed/official overall is recomputed exactly from
    # the counts, never taken from this value.
    stored_overall_raw = record.get("overall")
    stored_overall = (None if stored_overall_raw is None
                      else _finite_score(stored_overall_raw))
    version = record.get("criteria_version")
    if version not in bs.KNOWN_CRITERIA_VERSIONS:
        return _stamp_rejected(
            f"không rõ version của stamp (criteria_version={version!r}); chỉ nhận "
            "'v1'/'v2' đúng chữ nên điểm của stamp này không được hiện "
            "và không vào official",
            criteria_version=None, gate_set=gate, stored_overall=stored_overall)
    level_unstable = record.get("level_unstable")
    level_unstable = level_unstable if isinstance(level_unstable, bool) else None
    try:
        axes = bs.validate_axes(record.get("axes"))
    except ValueError as exc:
        return _stamp_rejected(
            f"stamp {version} không đạt cổng điểm trục: {exc}",
            criteria_version=version, gate_set=gate, stored_overall=stored_overall)
    if version == "v1":
        if stored_overall_raw is not None and stored_overall is None:
            return _stamp_rejected(
                f"overall của stamp v1 không phải điểm hợp lệ trong [0, 100]: "
                f"{stored_overall_raw!r}",
                criteria_version=version, gate_set=gate)
        overall = stored_overall
        level = record.get("level")
        if level is not None:
            level_number = level.get("level") if isinstance(level, dict) else None
            if not isinstance(level_number, int) or isinstance(level_number, bool) \
                    or level_number not in range(1, bc.LEVEL_COUNT + 1):
                return _stamp_rejected(
                    f"bậc (level) của stamp v1 không hợp lệ: {level!r}",
                    criteria_version=version, gate_set=gate,
                    stored_overall=stored_overall)
        status = {axis: (bc.AXIS_STATUS_OK if axes[axis] is not None
                         else bc.AXIS_STATUS_NO_TASKS) for axis in bc.AXES}
        return {"ok": True, "error": None, "criteria_version": version,
                "gate_set": gate, "axes": axes, "axes_counts": None,
                "axes_status": status, "overall": overall,
                "stored_overall": stored_overall,
                "overall_axes": bc.overall_axes_count(axes),
                "level": level, "level_unstable": level_unstable}
    # v2: counts are the ground truth. The axis scores must match
    # them exactly; the displayed overall is recomputed exactly from
    # them (bc.run_overall over the validated axes — exact Fraction
    # arithmetic), and the stamp's stored overall is historical only.
    counts_raw = record.get("axes_counts")
    if counts_raw is None:
        return _stamp_rejected(
            "stamp v2 thiếu axes_counts: điểm trục v2 là tỉ lệ đạt nên "
            "không có số task chống lưng thì không hiện điểm và không vào official",
            criteria_version=version, gate_set=gate, stored_overall=stored_overall)
    try:
        counts = bs.validate_axes_counts(counts_raw, axes)
    except ValueError as exc:
        return _stamp_rejected(
            f"stamp v2 không đạt cổng chống bịa: {exc}",
            criteria_version=version, gate_set=gate, stored_overall=stored_overall)
    overall = bc.run_overall(axes)
    if stored_overall_raw is not None and stored_overall is None:
        return _stamp_rejected(
            f"overall của stamp v2 không phải điểm hợp lệ trong [0, 100]: "
            f"{stored_overall_raw!r}",
            criteria_version=version, gate_set=gate)
    if (stored_overall is None) != (overall is None):
        return _stamp_rejected(
            f"overall của stamp v2 ({stored_overall_raw!r}) không khớp overall "
            f"tính lại từ axes_counts ({overall!r})",
            criteria_version=version, gate_set=gate, stored_overall=stored_overall)
    if stored_overall is not None and overall is not None:
        # A deviation of at most 0.1 is the float .x5-boundary
        # rounding error of stamps written before the exact fix:
        # accepted, with the exact overall displayed. Beyond 0.1 the
        # stored overall contradicts its own counts — refused.
        deviation = abs(Fraction(Decimal(str(stored_overall)))
                        - Fraction(Decimal(str(overall))))
        if deviation > Fraction(1, 10):
            return _stamp_rejected(
                f"overall của stamp v2 ({stored_overall_raw!r}) lệch overall "
                f"tính lại từ axes_counts ({overall!r}) quá 0,1 — ngoài sai số "
                "làm tròn float ở biên .x5",
                criteria_version=version, gate_set=gate,
                stored_overall=stored_overall)
    status = bc.axes_status_for(counts)
    stamp_status = record.get("axes_status")
    if stamp_status is not None and stamp_status != status:
        return _stamp_rejected(
            f"axes_status của stamp v2 không khớp axes_counts: "
            f"{stamp_status!r} != {status!r}",
            criteria_version=version, gate_set=gate, stored_overall=stored_overall)
    overall_axes = bc.overall_axes_count(axes)
    stamp_overall_axes = record.get("overall_axes")
    if stamp_overall_axes is not None and (
            not isinstance(stamp_overall_axes, int)
            or isinstance(stamp_overall_axes, bool)
            or stamp_overall_axes != overall_axes):
        return _stamp_rejected(
            f"overall_axes của stamp v2 ({stamp_overall_axes!r}) không khớp "
            f"số trục có dữ liệu tính lại ({overall_axes})",
            criteria_version=version, gate_set=gate, stored_overall=stored_overall)
    # The stamp's level belongs to its stored overall (an old float
    # overall at a .x5 boundary carries that number's level); the
    # displayed level is derived from the exact overall.
    stored_level = bc.level_for(stored_overall)
    stored_level_number = stored_level.number if stored_level is not None else None
    stamp_level = record.get("level")
    raw_level_number = stamp_level.get("level") if isinstance(stamp_level, dict) else None
    stamp_level_number = (raw_level_number
                          if isinstance(raw_level_number, int)
                          and not isinstance(raw_level_number, bool) else None)
    if stamp_level is None and stored_level_number is not None:
        return _stamp_rejected(
            "stamp v2 có overall nhưng thiếu level (bậc Dreyfus)",
            criteria_version=version, gate_set=gate, stored_overall=stored_overall)
    if stamp_level is not None and stamp_level_number != stored_level_number:
        return _stamp_rejected(
            f"bậc (level) của stamp v2 không khớp overall đã lưu: stamp ghi "
            f"{stamp_level!r}, overall đã lưu {stored_overall_raw!r} là bậc "
            f"{stored_level_number!r}",
            criteria_version=version, gate_set=gate, stored_overall=stored_overall)
    level = bc.level_to_dict(bc.level_for(overall))
    return {"ok": True, "error": None, "criteria_version": version,
            "gate_set": gate, "axes": axes, "axes_counts": counts,
            "axes_status": status, "overall": overall,
            "stored_overall": stored_overall,
            "overall_axes": overall_axes, "level": level,
            "level_unstable": level_unstable}


def list_runs(state_dir: Path, store: bs.BenchStore | None = None) -> tuple[list[dict], dict]:
    """History for the Bench page.

    One row per (run folder, model, set). A Kite row carries the 8 axis
    scores, the overall and the Dreyfus level from the run's criteria
    stamp — after the stamp passes :func:`validate_stamp_record` (v2
    counts reproduce the scores, the overall matches the recomputation
    from those counts, the version is a known ``"v1"``/``"v2"``); a
    refused stamp's row shows no scores and carries ``stamp_error``.
    An external row carries only ``passed``/``total``/``percent`` (+
    Wilson interval): its ``axes``/``overall``/``level`` are always
    ``None`` — a single percent is never converted into axes.
    ``official`` is the official summary over the stamps that passed
    the gate (refused stamps count as excluded runs, never averaged
    in). One broken stamp never crashes the history: it is refused,
    a warning is logged, and every other run still lists.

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
    official_inputs: list[dict] = []
    refused_stamps = 0
    for path in _results_files(state_dir):
        try:
            results = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(results, dict):
            logger.warning("bench history: %s không phải mapping JSON, bỏ qua", path)
            continue
        folder = path.parent.name
        raw_label = results.get("label")
        label = raw_label if isinstance(raw_label, str) and raw_label else folder
        raw_started = results.get("started")
        started = raw_started if isinstance(raw_started, str) else ""
        records = criteria_records(results)
        # Every stamp faces the gate before it can show a score or join
        # the official overall. A refused stamp is excluded from the
        # official inputs (counted as an excluded run below) and its
        # row carries the refusal reason instead of scores.
        stamps: dict[str, dict] = {}
        for stamp_model, stamp_record in records.items():
            stamp = validate_stamp_record(stamp_record)
            stamps[stamp_model] = stamp
            if stamp["ok"]:
                official_inputs.append(
                    {"criteria_version": stamp["criteria_version"],
                     "gate_set": stamp["gate_set"], "overall": stamp["overall"]})
            else:
                refused_stamps += 1
                logger.warning(
                    "bench history: stamp bị từ chối ở %s (model %s): %s",
                    folder, stamp_model, stamp["error"])
        indexed = index.get(label) or index.get(folder)
        models = results.get("models")
        if not isinstance(models, dict):
            models = {}
        for model, entry in models.items():
            if not isinstance(entry, dict):
                entry = {}
            record = records.get(model)
            config = record.get("system_config") if isinstance(record, dict) else None
            worker = (config.get("worker") if isinstance(config, dict) else None) \
                or (indexed or {}).get("worker")
            if not isinstance(worker, str) or not worker:
                worker = None

            def outcomes_of(key: str) -> list[dict]:
                raw = entry.get(key)
                if not isinstance(raw, list):
                    return []
                return [item for item in raw if isinstance(item, dict)]

            v1_outcomes = outcomes_of("v1")
            code_outcomes = outcomes_of("code")
            lead_outcomes = outcomes_of("lead")
            # External outcomes, grouped by their own set: only the v1
            # tasks belong to a set; the old code tasks (C1-C8) are Kite's.
            by_set: dict[str, list[dict]] = {}
            for outcome in v1_outcomes:
                by_set.setdefault(set_of_task.get(str(outcome.get("id")), "unknown"),
                                  []).append(outcome)
            stamp = stamps.get(model)
            if indexed is not None:
                # A run started from a set button: the row(s) belong to
                # that set. An external set gets % rows only — even when
                # the file carries a criteria stamp (the stamp mixes every
                # v1 task in the run, so it is not this set's score).
                set_id = str(indexed.get("set_id") or "unknown")
                if set_id == SET_KITE:
                    rows.append(_kite_row(folder, label, started, model, worker, stamp,
                                          v1_outcomes, code_outcomes, set_names,
                                          lead_outcomes=lead_outcomes))
                else:
                    # Only this set's own outcomes: another set's tasks
                    # that happened to run in the same run are NOT this
                    # set's score (an empty list means the set ran zero
                    # tasks here, not that it inherits the run's total).
                    rows.append(_external_row(folder, label, started, model, worker, set_id,
                                              set_names, by_set.get(set_id, [])))
            elif record is not None:
                # A stamped run (no label): the stamp is its score —
                # validated scores when it passes the gate, a flagged
                # scoreless row when it does not (including a stamp
                # whose overall is still None because no axis reached
                # 3 tasks: axes_status explains the missing overall).
                rows.append(_kite_row(folder, label, started, model, worker, stamp,
                                      v1_outcomes, code_outcomes, set_names,
                                      lead_outcomes=lead_outcomes))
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
                                      lead_outcomes=lead_outcomes,
                                      note="lần chạy cũ (trước chuẩn v1): chỉ có % task đúng, "
                                           "không có điểm trục"))
    official = bc.official_overall(official_inputs, gate_set="gate-v1")
    # Refused stamps are excluded runs: counted, never averaged in.
    official["excluded_runs"] += refused_stamps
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
                "axes": None, "axes_counts": None, "axes_status": None,
                "overall": None, "stored_overall": None, "overall_axes": None,
                "level": None,
                "criteria_version": None, "gate_set": None, "stamp_error": None})
    return row


def _kite_row(folder: str, label: str, started: str, model: str, worker: str | None,
              stamp: dict | None, v1_outcomes: list[dict], code_outcomes: list[dict],
              set_names: dict, note: str = "",
              lead_outcomes: list[dict] | None = None) -> dict:
    """A Kite run's row: the raw pass count plus the 8 axes, the overall
    and the Dreyfus level — from the run's validated stamp verdict
    (:func:`validate_stamp_record`), never copied unchecked from the
    raw stamp.

    ``stamp`` is ``None`` when the run has no criteria stamp at all
    (pre-v1): axes/overall/level stay ``None`` with a note. A stamp
    that passed the gate contributes its validated axes/counts/status
    and the overall/level derived from them (a v1 stamp's numbers
    verbatim, range-checked); a stamp whose overall is ``None`` (no
    axis reached 3 tasks) still returns its axes/status — the status
    says why. A refused stamp (``stamp["ok"]`` false) shows no scores
    at all: every axis ``None``, no overall/level, ``stamp_error``
    carrying the refusal reason — the run's raw pass count still
    shows, because that comes from its outcomes, not from the stamp.
    """
    outcomes = list(v1_outcomes) + list(code_outcomes) + list(lead_outcomes or [])
    passed = sum(1 for item in outcomes if item.get("passed"))
    total = len(outcomes)
    percent, ci95 = _wilson_percent(passed, total)
    row = _base_row(folder, label, started, model, worker, SET_KITE, set_names)
    row.update({"kind": "kite", "passed": passed, "total": total,
                "percent": percent, "ci95": ci95,
                "tasks": [str(item.get("id")) for item in outcomes],
                "failed": [str(item.get("id")) for item in outcomes if not item.get("passed")]})
    if stamp is None:
        row.update({"axes": None, "radar": None, "axes_counts": None,
                    "axes_status": None, "overall": None, "stored_overall": None,
                    "overall_axes": None,
                    "level": None, "level_unstable": None,
                    "criteria_version": None, "gate_set": None, "stamp_error": None,
                    "note": note or "lần chạy chưa có dấu chấm điểm "
                                    "(chưa chạy bài nào khai trục chính)"})
    elif not stamp["ok"]:
        empty_axes = {axis: None for axis in bc.AXES}
        row.update({"axes": empty_axes, "radar": bc.radar_data(empty_axes),
                    "axes_counts": None, "axes_status": None,
                    "overall": None, "stored_overall": stamp["stored_overall"],
                    "overall_axes": 0,
                    "level": None, "level_unstable": None,
                    "criteria_version": stamp["criteria_version"],
                    "gate_set": stamp["gate_set"],
                    "stamp_error": stamp["error"],
                    "note": f"stamp bị từ chối: {stamp['error']}"})
    else:
        if stamp["overall"] is not None:
            row_note = note
            if stamp["stored_overall"] is not None \
                    and stamp["stored_overall"] != stamp["overall"]:
                # The stamp's stored overall sat on a float .x5
                # boundary (deviation <= 0.1): the exact recomputation
                # from counts is what shows; the stored number stays
                # visible as history in stored_overall.
                row_note = note or (
                    f"overall tính lại chính xác từ axes_counts: "
                    f"{stamp['overall']:g} (stamp lưu "
                    f"{stamp['stored_overall']:g} do làm tròn float ở biên .x5)")
        elif stamp["criteria_version"] == "v1":
            row_note = note or ("stamp v1 chưa có điểm tổng "
                                "(giữ nguyên số v1, không tính lại)")
        else:
            row_note = note or ("chưa trục nào đủ dữ liệu "
                                "(mỗi trục cần ít nhất 3 task có trục chính là trục đó)")
        row.update({"axes": stamp["axes"],
                    "radar": bc.radar_data(stamp["axes"]),
                    "axes_counts": stamp["axes_counts"],
                    "axes_status": stamp["axes_status"],
                    "overall": stamp["overall"],
                    "stored_overall": stamp["stored_overall"],
                    "overall_axes": stamp["overall_axes"],
                    "level": stamp["level"],
                    "level_unstable": stamp["level_unstable"],
                    "criteria_version": stamp["criteria_version"],
                    "gate_set": stamp["gate_set"],
                    "stamp_error": None,
                    "note": row_note})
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

    try:
        with SQLiteSchedulerStore(Path(db_path)) as store:
            return leased_tasks(store)
    except Exception as exc:
        # Fail closed with the true reason: an unreadable scheduler store
        # means the exclusivity gate cannot prove no task holds the
        # worker — refuse the run (409), never a bare 500 and never a
        # silent pass. ``bench_start`` re-checks authoritatively.
        raise HTTPException(
            409, f"chưa chạy bench được: không đọc được trạng thái task đang "
                 f"chạy ({exc}); kiểm tra kho scheduler rồi đo lại") from exc


def _running_bench(ctx: Any) -> dict | None:
    """The bench run holding the lock right now, or None."""
    from .. import bench

    return bench.running_bench(Path(ctx.state_dir))


def _hold_bench_lock_for_delete(ctx: Any, set_id: str):
    """Take the bench flock for a set delete, or None when a run (or
    another delete) already holds it. Holding the lock across the disk
    removal is what makes delete and run mutually exclusive: checking
    ``_running_bench`` first and removing folders after leaves a window
    where a run starting in between loads a half-deleted set. With the
    flock held, ``bench.acquire_lock`` refuses the new run instead."""
    import os

    from .. import bench, joblock

    record = {"pid": os.getpid(), "label": f"đang xóa bộ bench {set_id}",
              "out": "", "started": time.strftime("%Y-%m-%d %H:%M")}
    return joblock.hold(Path(ctx.state_dir) / bench.LOCK_NAME, record)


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

    def _sets_payload() -> dict:
        # Broken task dirs block every run (the global gate in
        # bench_set_run), so the list reports them beside the sets: the
        # page locks every run button with that reason instead of
        # letting the owner click into the 409.
        broken = [p.name for p in
                  bench_loader.broken_task_dirs(_tasks_root(ctx.state_dir))]
        return {"sets": list_sets(ctx.state_dir, store),
                "broken_task_dirs": sorted(broken)}

    @router.get("/api/bench/sets")
    async def bench_sets(request: Request):
        auth(request)
        # The scan parses every task.yaml on disk; in a worker thread
        # it cannot stall the event loop (health, login, every other
        # page) behind one sets call — same pattern as bench_runs.
        return await asyncio.to_thread(_sets_payload)

    @router.get("/api/bench/sets/{set_id}")
    async def bench_set_detail(set_id: str, request: Request):
        auth(request)
        entry = await asyncio.to_thread(describe_set, ctx.state_dir, set_id, store)
        if entry is None:
            raise HTTPException(404, f"không có bộ bench {set_id!r}")
        return entry

    @router.post("/api/bench/sets", status_code=201)
    async def bench_set_create(request: Request, file: UploadFile | None = File(None),
                               link: str = Form(""), name: str = Form(""),
                               repo_checkout: str = Form(""),
                               agent_timeout: float = Form(DEFAULT_AGENT_TIMEOUT),
                               test_timeout: float = Form(DEFAULT_TEST_TIMEOUT),
                               axis: str = Form(""),
                               par_seconds: float | None = Form(None),
                               cost_budget_gpu_minutes: float | None = Form(None),
                               cost_budget_usd: float | None = Form(None),
                               expected_files: str = Form(""),
                               lesson_ref: str = Form("")):
        session = auth(request)
        if bool(file is not None and (file.filename or "")) == bool(link.strip()):
            raise HTTPException(400, "thêm bench bằng đúng một cách: tải file lên HOẶC dán link ngoài")
        for field_name, value in (("agent_timeout", agent_timeout),
                                  ("test_timeout", test_timeout)):
            if not (math.isfinite(value) and value > 0):
                raise HTTPException(400, f"{field_name} phải là số giây dương hữu hạn")
        # Primary-axis declaration at import (chuẩn v2, before any task
        # runs): ``axis`` is the override text — one axis, or scoped
        # pairs (per-category for Terminal-Bench zip imports, per-repo /
        # per-instance for SWE-bench JSON); empty keeps each importer's
        # own mapping (TB category/tag map with a recorded Coding
        # default, SWE Coding). The par / budget / expected_files /
        # lesson_ref fields supply an overridden axis's required field.
        # The text is parsed per detected format below; a bad axis or
        # non-positive number is a 400, an axis missing its field skips
        # that task with the importer's reason (listed in ``skipped``),
        # and the response carries the set-level import report
        # (``warnings`` + per-task ``import_report`` with axis_source).
        for field_name, value in (("par_seconds", par_seconds),
                                  ("cost_budget_gpu_minutes", cost_budget_gpu_minutes),
                                  ("cost_budget_usd", cost_budget_usd)):
            if value is not None and not (math.isfinite(value) and value > 0):
                raise HTTPException(400, f"{field_name} phải là số dương hữu hạn")
        import_expected_files = [p.strip() for p in expected_files.split(",") if p.strip()]
        import_lesson_ref = lesson_ref.strip() or None
        axis_declared = bool(
            axis.strip()
            or par_seconds is not None or cost_budget_gpu_minutes is not None
            or cost_budget_usd is not None or import_expected_files or import_lesson_ref)
        axis_not_applicable_msg = (
            "đè trục (axis) và các trường par/ngân sách/expected_files/lesson_ref ở form "
            "thêm bộ chỉ áp cho import Terminal-Bench (zip) và SWE-bench (JSON); file này "
            "là bộ bài tự khai trục trong task nên khai báo trục ở form không áp được — "
            "bỏ các trường trục, hoặc khai trục ngay trong từng task")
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
            # The download uses the pasted URL as-is; what is stored and
            # returned is the redacted form (see _redact_url_credentials).
            origin = {"type": "link", "url": _redact_url_credentials(link.strip()),
                      "filename": filename}
        try:
            fmt = sniff_format(data, filename)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        # A bench name is the set's identity on the page: two sets with
        # the same name (or a name slugging to an existing id, builtin
        # ids included) would be indistinguishable cards, so the add
        # refuses with 409 naming the clash instead of silently
        # suffixing the id ('-2') and creating a duplicate-named set.
        # The check runs again right before the store write below, so
        # two tabs adding the same name at once cannot both slip past
        # the snapshot taken here.
        display_name = name.strip() or Path(filename).stem
        set_id = slugify_set_id(display_name)

        def _name_clash() -> str | None:
            for existing in store.list_sets():
                if existing.id == set_id or \
                        existing.name.strip().casefold() == display_name.casefold():
                    return existing.id
            return set_id if set_id in BUILTIN_SETS else None

        clash_id = _name_clash()
        if clash_id is not None:
            raise HTTPException(
                409, f"đã có bộ bench tên {display_name!r} (id {clash_id!r}): "
                     "đổi tên bộ bench rồi thêm lại")
        dest_root = _tasks_root(ctx.state_dir)
        dest_root.mkdir(parents=True, exist_ok=True)
        imported: list[str] = []
        skipped: list[dict] = []
        import_report: list[dict] = []
        status = "ready"
        note = ""
        # The declaration made at import time, stored on the set: a
        # pending_checkout set keeps it (with its instances) so the
        # later checkout applies exactly what was declared here.
        declaration = _axis_declaration(
            axis, par_seconds=par_seconds,
            cost_budget_gpu_minutes=cost_budget_gpu_minutes,
            cost_budget_usd=cost_budget_usd,
            expected_files=import_expected_files,
            lesson_ref=import_lesson_ref,
            agent_timeout=agent_timeout, test_timeout=test_timeout)
        pending_items: list[dict] = []
        try:
            if fmt == "zip":
                try:
                    tb_axis, tb_axis_by_category = bi.parse_axis_override(axis)
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
                imported, skipped, import_report = _import_zip(
                    data, dest_root, set_id,
                    axis=tb_axis, axis_by_category=tb_axis_by_category or None,
                    par_seconds=par_seconds,
                    cost_budget_gpu_minutes=cost_budget_gpu_minutes,
                    cost_budget_usd=cost_budget_usd,
                    expected_files=import_expected_files or None,
                    lesson_ref=import_lesson_ref)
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
                    try:
                        swe_axis, swe_axis_by_repo, swe_axis_by_instance = (
                            bi.parse_swe_axis_override(axis))
                    except ValueError as exc:
                        raise HTTPException(400, str(exc)) from exc
                    checkout = Path(repo_checkout).expanduser() if repo_checkout.strip() else None
                    if checkout is None:
                        # The set waits for a checkout: its instances AND
                        # the axis declaration are stored on the set, so
                        # completing it later (POST .../checkout) applies
                        # the declaration as made here — nothing is
                        # re-entered and no declared number is lost.
                        status = "pending_checkout"
                        note = ("đã nhận {} instance SWE-bench nhưng chưa nhập được: cần đường dẫn "
                                "checkout của repo ở base_commit để giải test_patch thành file test "
                                "(xem import_swebench). Khai báo trục đã lưu ({}); hoàn tất bằng "
                                "checkout để áp khai báo đã lưu, không cần khai lại.").format(
                                    len(items), _declaration_summary(declaration))
                        pending_items = items
                        imported = []
                        skipped = [{"task_id": str(item.get("instance_id")),
                                    "reason": "chưa có repo_checkout"} for item in items]
                    else:
                        if not checkout.is_dir():
                            raise HTTPException(400, f"repo_checkout {checkout} không phải thư mục")
                        imported, skipped, import_report = _import_swe_items(
                            items, dest_root, checkout=checkout,
                            agent_timeout=agent_timeout, test_timeout=test_timeout,
                            axis=swe_axis, axis_by_repo=swe_axis_by_repo,
                            axis_by_instance=swe_axis_by_instance,
                            par_seconds=par_seconds,
                            cost_budget_gpu_minutes=cost_budget_gpu_minutes,
                            cost_budget_usd=cost_budget_usd,
                            expected_files=import_expected_files,
                            lesson_ref=import_lesson_ref)
                        if not imported:
                            raise ValueError("không nhập được instance SWE-bench nào: "
                                             + "; ".join(s.get("reason", "") for s in skipped))
                else:
                    if axis_declared:
                        raise HTTPException(400, axis_not_applicable_msg)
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
                if axis_declared:
                    raise HTTPException(400, axis_not_applicable_msg)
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
        # Set-level import report: every importer warning (default-axis
        # tasks, downgrades for a missing par, ...) flattened, plus the
        # per-task axis decision rows — the owner sees what the import
        # decided instead of having to open each task.yaml.
        import_warnings = [w for row in import_report for w in row.get("warnings", [])]
        import_warnings += [w for row in skipped for w in row.get("warnings", []) or []]
        # A pending set keeps the whole declaration (axis fields +
        # timeouts) so its checkout applies the import as declared;
        # a completed set keeps it when an axis was declared.
        stored_declaration = declaration if (
            axis_declared or status == "pending_checkout") else {}
        entry = {"id": set_id, "name": display_name,
                 "kind": "custom", "format": fmt, "origin": origin,
                 "task_count": task_count, "imported": len(imported),
                 # V5-2: loaded = bài đã nạp chạy được ngay (pending
                 # checkout thì 0); source_total = tổng bài trong file.
                 "task_count_loaded": len(imported), "source_total": task_count,
                 "source_name": (origin.get("filename") or origin.get("url") or None),
                 "task_ids": imported, "skipped": skipped,
                 "warnings": import_warnings, "import_report": import_report,
                 "status": status, "note": note,
                 "axis_declaration": stored_declaration,
                 "pending_count": len(pending_items),
                 "created_at": time.strftime("%Y-%m-%d %H:%M")}
        # Sets + runs go through the store now: the set row (scoring kind
        # "external" — a custom set's runs report % only) plus its detail
        # row (format/origin/status/note/task ids/skipped, the stored
        # axis declaration and, for a pending set, its instances). No
        # JSON file is written any more.
        source = origin.get("url") if origin.get("type") == "link" else origin.get("filename", "")
        # Re-check the name clash at write time: another tab may have
        # added the same name while this import was running — refuse
        # (and remove the task folders just imported) rather than let
        # the store's first-write-wins hide the second set.
        clash_id = _name_clash()
        if clash_id is not None:
            _remove_task_folders(dest_root, imported)
            raise HTTPException(
                409, f"đã có bộ bench tên {display_name!r} (id {clash_id!r}): "
                     "đổi tên bộ bench rồi thêm lại")
        added = False
        try:
            store.add_set(entry["name"], "external", task_count, source=source or "",
                          added_at=entry["created_at"][:10], set_id=set_id)
            added = True
            store.set_set_detail(set_id, format=fmt,
                                 origin_type=origin.get("type", ""),
                                 origin_url=origin.get("url", ""),
                                 origin_filename=origin.get("filename", ""),
                                 status=status, note=note, task_ids=imported,
                                 skipped=skipped, created_at=entry["created_at"],
                                 axis_declaration=stored_declaration,
                                 pending_items=pending_items)
        except Exception:
            # Kho hỏng sau khi thư mục bài đã ghi: dọn thư mục vừa nhập
            # rồi mới báo lỗi — không để bài mồ côi ngoài sổ. Hàng bộ
            # vừa thêm (add_set xong, set_set_detail hỏng) cũng phải
            # gỡ: bộ rỗng mồ côi trong kho hiện thành bộ "ready" 0 bài
            # và chặn lần nhập lại cùng tên.
            _remove_task_folders(dest_root, imported)
            # Chỉ gỡ hàng bộ khi chính lần tạo này đã thêm nó: add_set
            # thua đua (trùng khóa chính với lần tạo thắng chen giữa
            # kiểm tra tên và ghi kho) thì hàng trong kho là của lần
            # tạo thắng — gỡ nó là xóa bộ của người khác. Lần tạo thua
            # đua nhận 409 trùng tên như đường kiểm tra lại ở trên,
            # không phải 500.
            if added:
                try:
                    store.delete_set(set_id)
                except Exception:
                    pass
                raise
            clash_id = _name_clash()
            if clash_id is not None:
                raise HTTPException(
                    409, f"đã có bộ bench tên {display_name!r} (id {clash_id!r}): "
                         "đổi tên bộ bench rồi thêm lại")
            raise
        audit(session, "bench_set_create", set_id, True,
              {"format": fmt, "task_count": task_count, "imported": len(imported)})
        return entry

    @router.post("/api/bench/sets/{set_id}/checkout")
    async def bench_set_checkout(set_id: str, body: CheckoutIn, request: Request):
        """Complete a ``pending_checkout`` SWE set with its repo checkout.

        The instances and the primary-axis declaration stored at import
        time are applied as stored — the only new input is the checkout
        path, so no declared axis, par, budget or file list is ever
        re-entered. The set stays ``pending_checkout`` when nothing
        imports (the skip reasons say why); a completed set keeps its
        stored declaration as the record of what was applied.
        """
        session = auth(request)
        stored = store.get_set(set_id)
        if stored is None or set_id in BUILTIN_SETS:
            raise HTTPException(404, f"không có bộ bench {set_id!r}")
        detail = store.get_set_detail(set_id)
        if detail is None or detail.status != "pending_checkout":
            raise HTTPException(409, "bộ bench này không ở trạng thái chờ checkout "
                                     "(pending_checkout) nên không hoàn tất bằng checkout được")
        if not detail.pending_items:
            raise HTTPException(409, "bộ chờ này không còn dữ liệu instance đã lưu "
                                     "(bộ được tạo trước khi có lưu khai báo trục); "
                                     "nhập lại file kèm repo_checkout để hoàn tất")
        if not body.repo_checkout.strip():
            raise HTTPException(400, "cần repo_checkout: đường dẫn checkout của repo "
                                     "ở base_commit để giải test_patch thành file test")
        checkout = Path(body.repo_checkout).expanduser()
        if not checkout.is_dir():
            raise HTTPException(400, f"repo_checkout {checkout} không phải thư mục")
        declaration = dict(detail.axis_declaration)
        try:
            swe_axis, swe_axis_by_repo, swe_axis_by_instance = (
                bi.parse_swe_axis_override(str(declaration.get("axis") or "")))
        except ValueError as exc:
            raise HTTPException(400, f"khai báo trục đã lưu không đọc được: {exc}") from exc
        expected = declaration.get("expected_files")
        expected_files = [str(p) for p in expected] if isinstance(expected, list) else []
        lesson_ref = declaration.get("lesson_ref")
        dest_root = _tasks_root(ctx.state_dir)
        dest_root.mkdir(parents=True, exist_ok=True)
        imported, skipped, import_report = _import_swe_items(
            [dict(item) for item in detail.pending_items], dest_root,
            checkout=checkout,
            agent_timeout=_declaration_timeout(declaration, "agent_timeout",
                                               DEFAULT_AGENT_TIMEOUT),
            test_timeout=_declaration_timeout(declaration, "test_timeout",
                                              DEFAULT_TEST_TIMEOUT),
            axis=swe_axis, axis_by_repo=swe_axis_by_repo,
            axis_by_instance=swe_axis_by_instance,
            par_seconds=declaration.get("par_seconds"),
            cost_budget_gpu_minutes=declaration.get("cost_budget_gpu_minutes"),
            cost_budget_usd=declaration.get("cost_budget_usd"),
            expected_files=expected_files,
            lesson_ref=lesson_ref if isinstance(lesson_ref, str) and lesson_ref else None)
        if not imported:
            raise HTTPException(400, "không nhập được instance SWE-bench nào: "
                                     + "; ".join(s.get("reason", "") for s in skipped))
        status = "partial" if skipped else "ready"
        try:
            store.update_set_detail(set_id, status=status, note="",
                                    task_ids=imported, skipped=skipped,
                                    pending_items=[])
        except Exception:
            _remove_task_folders(dest_root, imported)
            raise
        import_warnings = [w for row in import_report for w in row.get("warnings", [])]
        import_warnings += [w for row in skipped for w in row.get("warnings", []) or []]
        origin: dict[str, Any] = {"type": detail.origin_type or "file",
                                  "filename": detail.origin_filename}
        if detail.origin_type == "link":
            origin["url"] = detail.origin_url
        entry = {"id": set_id, "name": stored.name, "kind": "custom",
                 "format": detail.format or None, "origin": origin,
                 "task_count": len(imported) + len(skipped),
                 "imported": len(imported),
                 "task_count_loaded": len(imported),
                 "source_total": len(imported) + len(skipped),
                 "source_name": (origin.get("filename") or origin.get("url") or None),
                 "task_ids": imported,
                 "skipped": skipped, "warnings": import_warnings,
                 "import_report": import_report, "status": status, "note": "",
                 "axis_declaration": declaration, "pending_count": 0,
                 "created_at": detail.created_at}
        audit(session, "bench_set_checkout", set_id, True,
              {"imported": len(imported), "skipped": len(skipped)})
        return entry

    @router.delete("/api/bench/sets/{set_id}")
    async def bench_set_delete(set_id: str, request: Request):
        """Delete a user-added bench set (Việc 5, quyết Thuận 03/12).

        Only a custom set can be deleted: the three built-ins are
        computed from the code and the disk, not stored rows, and
        refuse with 409. While any bench run holds the lock the
        delete also refuses (409): an offline run executes every v1
        task on disk, so removing a set's task folders mid-run would
        change what the run measures. The delete holds the bench
        flock itself across the removal (``_hold_bench_lock_for_delete``)
        so a run starting at the same moment is refused by
        ``acquire_lock`` instead of loading a half-deleted set. The
        delete removes the set's task folders and its run-history
        folders from disk first (an ``OSError`` refuses with the set
        intact, so the delete can be retried), then the store row —
        runs and detail by cascade, run labels explicitly (see
        ``BenchStore.delete_set``) — so list, detail, disk and
        history all lose the set together.
        """
        session = auth(request)
        if set_id in BUILTIN_SETS:
            raise HTTPException(409, "bộ có sẵn không xóa được: Kite (nội bộ), "
                                     "Terminal-Bench và SWE-bench là bộ gốc của Kite")
        stored = store.get_set(set_id)
        if stored is None:
            raise HTTPException(404, f"không có bộ bench {set_id!r}")
        lock_handle = await asyncio.to_thread(_hold_bench_lock_for_delete, ctx, set_id)
        if lock_handle is None:
            running = await asyncio.to_thread(_running_bench, ctx) or {}
            running_label = str(running.get("label") or
                                Path(str(running.get("out") or "")).name or "")
            running_owner = store.get_run_label(running_label) if running_label else None
            if running_owner is not None and running_owner.set_id == set_id:
                raise HTTPException(409, f"bộ bench này đang chạy ({running_label}): "
                                         "chờ lần đo xong rồi xóa")
            raise HTTPException(409, "đang có một lần đo chạy ({}): lần đo thực thi mọi "
                                     "bài trên đĩa nên chờ nó xong rồi xóa bộ".format(
                                         running_label or "không rõ nhãn"))
        try:
            task_ids = _set_task_ids_on_disk(ctx.state_dir, set_id, store)
            run_folders = _run_folders_for_set(ctx.state_dir, store, set_id, task_ids)
            try:
                removed_tasks, removed_runs = await asyncio.to_thread(
                    _remove_set_disk, ctx.state_dir, task_ids, run_folders)
            except OSError as exc:
                # Never echo str(exc): it carries the absolute server path
                # of the folder that failed. Error type + strerror say
                # enough to act on without leaking the path (A2 probe).
                reason = exc.strerror or type(exc).__name__
                raise HTTPException(409, f"chưa xóa được bộ bench trên đĩa "
                                         f"({type(exc).__name__}: {reason}); bộ vẫn "
                                         "còn nguyên, sửa lỗi đĩa rồi xóa lại") from exc
            if not store.delete_set(set_id):
                raise HTTPException(404, f"không có bộ bench {set_id!r}")
        finally:
            lock_handle.close()
        audit(session, "bench_set_delete", set_id, True,
              {"name": stored.name, "removed_tasks": removed_tasks,
               "removed_runs": removed_runs})
        return {"ok": True, "deleted": True, "id": set_id, "name": stored.name,
                "removed_tasks": removed_tasks, "removed_runs": removed_runs}

    @router.post("/api/bench/sets/{set_id}/run")
    async def bench_set_run(set_id: str, body: RunIn, request: Request):
        session = auth(request)
        entry = next((s for s in list_sets(ctx.state_dir, store) if s["id"] == set_id), None)
        if entry is None:
            raise HTTPException(404, f"không có bộ bench {set_id!r}")
        if entry.get("status") == "pending_checkout":
            raise HTTPException(409, "bộ bench này chưa nhập được (đang chờ repo_checkout "
                                     "để giải test_patch); hoàn tất bằng checkout "
                                     "(POST /api/bench/sets/{id}/checkout) rồi mới chạy được")
        # Cổng bài invalid của chính bộ này (chuẩn v2): bài thiếu trục chính
        # (hoặc invalid vì lý do khác) không nạp được nên lần chạy sẽ bỏ qua
        # nó lặng lẽ và đo thiếu bài so với bộ đã liệt kê — từ chối, nêu đúng
        # bài và lỗi đầu tiên của nó. Cổng này chạy trước cổng 0-task để bộ
        # chỉ có bài invalid không bị báo sai lý do "chưa nạp task nào".
        detail = describe_set(ctx.state_dir, set_id, store)
        invalid = [t for t in ((detail or {}).get("tasks") or []) if not t.get("ok")]
        if invalid:
            def _reason(task: dict) -> str:
                errors = task.get("errors") or []
                first = errors[0] if errors else {}
                message = first.get("message") or "không nạp được"
                field = first.get("field")
                return f"{task['id']} ({field}: {message})" if field else f"{task['id']} ({message})"

            listed = "; ".join(_reason(t) for t in invalid[:5])
            more = f" và {len(invalid) - 5} bài nữa" if len(invalid) > 5 else ""
            raise HTTPException(409, f"bộ bench này có {len(invalid)} bài không đạt chuẩn v2 "
                                     f"nên chưa chạy được: {listed}{more}. Sửa task.yaml "
                                     "(khai trục chính `axis` và trường bắt buộc của trục) "
                                     "rồi chạy lại")
        # Cổng thư mục bài hỏng: thư mục còn files//tests/ mà mất task.yaml
        # không nạp được và cũng không thuộc bộ nào đọc được nữa (mất
        # provenance) — chạy sẽ đo thiếu bài lặng lẽ. Cổng này toàn cục
        # như cổng invalid trong bench_start (lần chạy offline thực thi
        # mọi bài v1 trên đĩa).
        # Gốc bench không liệt kê được: loader trả một kết quả invalid
        # "unreadable" — nêu đúng lý do đó thay vì để cổng 0-task nói
        # sai "chưa nạp task nào".
        unreadable = [loaded for loaded in bench_loader.discover_tasks(_tasks_root(ctx.state_dir))
                      if loaded.task is None
                      and any(e.code == "unreadable" for e in loaded.errors)]
        if unreadable:
            raise HTTPException(409, f"chưa chạy bench được: {unreadable[0].errors[0].message}; "
                                     "kiểm tra quyền đọc thư mục bench rồi chạy lại")
        broken = bench_loader.broken_task_dirs(_tasks_root(ctx.state_dir))
        if broken:
            names = "; ".join(p.name for p in broken[:5])
            more_broken = f" và {len(broken) - 5} thư mục nữa" if len(broken) > 5 else ""
            raise HTTPException(409, f"có {len(broken)} thư mục bài bench hỏng (còn "
                                     f"files//tests/ nhưng thiếu task.yaml) nên chưa chạy "
                                     f"được: {names}{more_broken}. Khôi phục task.yaml "
                                     "(khai trục chính `axis` theo chuẩn v2) hoặc xóa "
                                     "thư mục bài hỏng rồi chạy lại")
        # Cổng theo số task chạy được THẬT trên đĩa
        # (``task_count_loaded``), không theo ``task_count`` đã lưu: bộ tự
        # thêm còn task_count > 0 nhưng thư mục task đã mất thì chạy sẽ
        # đo 0 bài — từ chối kèm lý do.
        if not entry.get("task_count_loaded",
                         entry.get("runnable", entry.get("task_count"))):
            if set_id == SET_SWE_BENCH:
                raise HTTPException(409, "bộ SWE-bench chưa có bài nào chạy được "
                                         "(chưa nạp instance nào): nhập instance "
                                         "SWE-bench kèm repo_checkout (checkout của "
                                         "repo ở base_commit) để nạp bài rồi chạy lại")
            raise HTTPException(409, "bộ bench này chưa có bài nào chạy được "
                                     "(chưa nạp task nào) nên không chạy được")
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
                running.get("label") or running.get("out") or "không rõ nhãn"))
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
        # restarts the same label never attributes it twice. The run has
        # REALLY started by now, so a label/audit write failure must not
        # turn the answer into a 500 ("nothing ran"): report the start
        # truthfully and flag the missing label instead.
        label_recorded = True
        try:
            store.record_run_label(folder, set_id, set_name=entry.get("name") or set_id,
                                   worker=body.worker, model=body.model,
                                   started=time.strftime("%Y-%m-%d %H:%M"))
        except Exception:
            logger.exception("bench run %s started but its label could not be recorded", folder)
            label_recorded = False
        try:
            audit(session, "bench_run", set_id, True,
                  {"label": folder, "suites": suites, "model": body.model, "worker": body.worker})
        except Exception:
            logger.exception("bench run %s started but its audit record failed", folder)
        note = ("lần đo chạy nền qua ops.bench_start; kết quả ở <state>/bench/<label>. "
                "Chưa kiểm trên runner thật trong môi trường này.")
        if not label_recorded:
            note += (" Lần đo đã khởi động nhưng không ghi được nhãn vào kho bench "
                     "(label_recorded=false): kết quả sẽ được quy về bộ theo "
                     "provenance của task thay vì nhãn lần đo.")
        return {**(result or {}), "set_id": set_id, "set_name": entry.get("name") or set_id,
                "label": folder, "suites": suites, "label_recorded": label_recorded,
                "note": note}

    @router.get("/api/bench/runs")
    async def bench_runs(request: Request):
        auth(request)
        rows, official = await asyncio.to_thread(list_runs, ctx.state_dir, store)
        return {"runs": rows, "official": official}

    @router.get("/api/bench/levels")
    async def bench_levels(request: Request):
        auth(request)
        # The five Dreyfus levels, thresholds straight from
        # bench_criteria.LEVELS (via bench_store.dreyfus_levels) — the
        # page's five-box selector reads them here instead of hard-coding
        # a threshold that could drift from the criteria version.
        return {"criteria_version": bc.CRITERIA_VERSION, "levels": bs.dreyfus_levels(),
                "min_tasks_per_axis": bc.MIN_TASKS_PER_AXIS,
                "axes": [{"axis": axis, "key": bc.AXIS_KEYS[axis]} for axis in bc.AXES]}

    return router
