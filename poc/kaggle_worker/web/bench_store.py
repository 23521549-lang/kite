"""Bench page state (trang Bench): bench sets and bench runs in one SQLite file.

This is the Bench page's own store. It deliberately does NOT touch the web's
shared tables (``poc/kaggle_worker/web/db.py``) or the scheduler store
(``poc/kaggle_worker/store.py``): those stay the single source of truth for
accounts/sessions and tasks, while this file is the single source of truth
for what the Bench page lists — which bench sets exist and how each run
scored. The only thing shared with the rest of bench is the frozen
criteria: axes, overall and Dreyfus come from ``bench_criteria`` (v1), so
this store can never drift from ``docs/bench-standard-v1.md`` §6.

State kept here
---------------
* A bench set (``bench_sets``): ``name``, ``kind`` (``"kite"`` or
  ``"external"``), ``task_count``, ``source`` (a file path or a link to
  where the set came from) and ``added_at`` (the date it was added,
  ``YYYY-MM-DD``).
* A bench run (``bench_runs``): which set (``set_id``), ``ran_at``
  (``YYYY-MM-DD``), the Kaggle ``worker`` that ran it, ``correct`` /
  ``total`` and the derived ``pct`` (``100 * correct / total``, rounded to
  one decimal place, half-up). A Kite run additionally carries the eight
  axis scores (``axes``), the derived ``overall`` (unweighted mean of the
  eight axes, one decimal, half-up) and the Dreyfus ``level`` (1..5). An
  external run carries NO axes, NO overall and NO level — its ``pct`` is
  its only score.
* A run label (``bench_run_labels``): which set a started run belongs to
  (``label`` -> ``set_id`` + ``worker`` / ``model`` / ``started``). This
  is the run index the Bench router used to keep in
  ``<state>/bench/runs.json``: a run is started before its scores exist,
  so it cannot be a ``bench_runs`` row yet (a Kite row requires the eight
  axes, an external row requires ``correct``/``total``). The label is
  what lets the history attribute a run's outcomes to exactly the set
  whose button started it — even when the run's ``results.json`` carries
  a criteria stamp that mixes every v1 task in the run. A label's
  ``set_id`` has NO foreign key: it may name one of the three computed
  built-in sets (``kite`` / ``terminal-bench`` / ``swe-bench``), which
  are derived from the code and the disk and are not stored rows.
* A set detail (``bench_set_details``): the extra fields of a
  user-added set that do not fit the six ``bench_sets`` columns —
  ``format`` (``zip``/``json``/``md``), ``origin`` (file name or link),
  ``status`` (``ready`` / ``partial`` / ``pending_checkout``), ``note``,
  the imported ``task_ids`` and the ``skipped`` reasons, ``created_at``.
  The response shape of ``GET /api/bench/sets`` is built from a stored
  set plus its detail row, so the page never has to read a JSON file.

Thang Dreyfus (``bench_criteria.LEVELS``, v1 — ngưỡng đều 20 điểm, điểm
đúng tại biên thuộc mức cao hơn; mức cuối đóng cả hai đầu)::

    L1  Novice            / Mới bắt đầu       [0, 20)
    L2  Advanced Beginner / Mới có kinh nghiệm [20, 40)
    L3  Competent         / Vững việc          [40, 60)
    L4  Proficient        / Thành thạo         [60, 80)
    L5  Expert            / Chuyên gia         [80, 100]

The thresholds are NOT copied here: :func:`dreyfus_levels` and
:func:`level_for_overall` read them from ``bench_criteria`` every time, so
changing a threshold is a criteria-version change (bench-standard §7),
never a silent edit of this file.

Save / restore / rollback
-------------------------
* Save: one SQLite file, by default ``<state>/bench-store.sqlite3``
  (:func:`BenchStore.default_path`). Every write runs inside one
  transaction (``with conn:``): it commits whole or rolls back whole, so a
  failed write never leaves a half-written run behind. SQLite runs in WAL
  mode with ``busy_timeout=5000`` and ``foreign_keys=ON``, like the web's
  own store.
* Restore (two ways, both all-or-nothing):
  1. File level — :meth:`BenchStore.backup` copies the live file with
     SQLite's online backup API; :meth:`BenchStore.restore` first validates
     a backup copy (schema + every row parses), takes a pre-restore backup
     of the current file, and only then swaps the file in atomically
     (temp file + ``os.replace``). The returned pre-restore backup undoes
     the restore.
  2. Data level — :meth:`BenchStore.snapshot` exports every set and run as
     plain JSON data; :meth:`BenchStore.restore_snapshot` validates the
     whole payload BEFORE deleting anything, then replaces the content in
     one transaction, so a bad payload leaves the old data untouched.
* Idempotent: :meth:`BenchStore.migrate` can run any number of times;
  :meth:`BenchStore.add_set` with an existing id returns the stored set
  unchanged (first write wins — use :meth:`BenchStore.update_set` to
  change it); :meth:`BenchStore.record_run` with an existing ``run_id``
  returns the stored run unchanged instead of recording it twice.
  Re-running the same import or the same run therefore never duplicates
  a set or a run.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid

from .. import bench_criteria as bc

SCHEMA_VERSION = 1
STORE_FILENAME = "bench-store.sqlite3"
KIND_KITE = "kite"
KIND_EXTERNAL = "external"
KINDS = (KIND_KITE, KIND_EXTERNAL)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bench_sets (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('kite', 'external')),
    task_count INTEGER NOT NULL CHECK (task_count >= 0),
    source TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bench_runs (
    id TEXT PRIMARY KEY,
    set_id TEXT NOT NULL REFERENCES bench_sets (id) ON DELETE CASCADE,
    ran_at TEXT NOT NULL,
    worker TEXT NOT NULL,
    correct INTEGER NOT NULL CHECK (correct >= 0),
    total INTEGER NOT NULL CHECK (total >= 1),
    pct REAL NOT NULL,
    axes_json TEXT,
    overall REAL,
    level INTEGER,
    criteria_version TEXT NOT NULL DEFAULT 'v1',
    created_ts REAL NOT NULL,
    CHECK (correct <= total)
);
CREATE INDEX IF NOT EXISTS bench_runs_set_idx ON bench_runs (set_id, ran_at);
CREATE TABLE IF NOT EXISTS bench_run_labels (
    label TEXT PRIMARY KEY,
    set_id TEXT NOT NULL,
    set_name TEXT NOT NULL DEFAULT '',
    worker TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    started TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bench_set_details (
    set_id TEXT PRIMARY KEY REFERENCES bench_sets (id) ON DELETE CASCADE,
    format TEXT NOT NULL DEFAULT '',
    origin_type TEXT NOT NULL DEFAULT '',
    origin_url TEXT NOT NULL DEFAULT '',
    origin_filename TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ready',
    note TEXT NOT NULL DEFAULT '',
    task_ids_json TEXT NOT NULL DEFAULT '[]',
    skipped_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT ''
);
"""


def dreyfus_levels() -> list[dict]:
    """The five Dreyfus levels with their thresholds, bilingual names.

    Read from ``bench_criteria.LEVELS`` (frozen v1), never copied here:
    ``[{"number": 1, "name_en": "Novice", "name_vi": "Mới bắt đầu",
    "low": 0, "high": 20}, ...]``. ``low`` is inclusive, ``high`` is
    exclusive, except level 5, which includes 100.
    """
    return [{"number": level.number, "name_en": level.name_en, "name_vi": level.name_vi,
             "desc_en": level.desc_en, "desc_vi": level.desc_vi,
             "low": level.low, "high": level.high} for level in bc.LEVELS]


def level_for_overall(overall: float | None) -> dict | None:
    """The Dreyfus level dict for a (rounded) overall, or ``None``.

    Same shape as :func:`bench_criteria.level_to_dict`, with the threshold
    range added: ``{"level": 4, "name_en": "Proficient",
    "name_vi": "Thành thạo", "range": [60, 80], ...}``.
    """
    level = bc.level_for(overall)
    if level is None:
        return None
    out = bc.level_to_dict(level)
    assert out is not None  # level is not None here; level_to_dict mirrors it
    out["range"] = [level.low, level.high]
    return out


@dataclass(frozen=True)
class BenchSet:
    """One bench set listed on the Bench page."""

    id: str
    name: str
    kind: str  # "kite" or "external"
    task_count: int
    source: str  # file path or link the set came from ("" when unknown)
    added_at: str  # YYYY-MM-DD

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "kind": self.kind,
                "task_count": self.task_count, "source": self.source, "added_at": self.added_at}


@dataclass(frozen=True)
class BenchRun:
    """One bench run: which set, when, on which Kaggle worker, how it scored.

    ``pct`` is always set (``100 * correct / total``). ``axes``,
    ``overall`` and ``level`` are set only for a Kite run; an external run
    has all three as ``None`` — its ``pct`` is its only score.
    """

    id: str
    set_id: str
    ran_at: str  # YYYY-MM-DD
    worker: str  # Kaggle worker that ran it
    correct: int
    total: int
    pct: float
    axes: dict[str, float] | None
    overall: float | None
    level: int | None  # Dreyfus level number 1..5, or None (external run)
    criteria_version: str

    def to_dict(self) -> dict:
        return {"id": self.id, "set_id": self.set_id, "ran_at": self.ran_at,
                "worker": self.worker, "correct": self.correct, "total": self.total,
                "pct": self.pct, "axes": dict(self.axes) if self.axes is not None else None,
                "overall": self.overall, "level": self.level,
                "level_detail": level_for_overall(self.overall),
                "criteria_version": self.criteria_version}


@dataclass(frozen=True)
class RunLabel:
    """Which set a started run belongs to (the old ``runs.json`` index).

    Recorded when ``POST /api/bench/sets/{id}/run`` starts a run — before
    any score exists. ``set_id`` may name a built-in set (``kite``,
    ``terminal-bench``, ``swe-bench``) that is not a stored row, so there
    is no foreign key on it.
    """

    label: str
    set_id: str
    set_name: str  # display name of the set at start time ("" when unknown)
    worker: str
    model: str
    started: str  # "YYYY-MM-DD HH:MM" at start time ("" when unknown)

    def to_dict(self) -> dict:
        return {"label": self.label, "set_id": self.set_id, "set_name": self.set_name,
                "worker": self.worker, "model": self.model, "started": self.started}


@dataclass(frozen=True)
class BenchSetDetail:
    """The extra fields of a user-added set (the old ``sets.json`` entry).

    ``format`` is ``zip`` / ``json`` / ``md``; ``origin_type`` is ``file``
    or ``link`` (``origin_url`` only for a link, ``origin_filename`` the
    uploaded file name or the link's last path part); ``status`` is
    ``ready`` / ``partial`` / ``pending_checkout``; ``task_ids`` are the
    task ids this upload brought in; ``skipped`` are
    ``{"task_id": ..., "reason": ...}`` rows for tasks that could not be
    imported.
    """

    set_id: str
    format: str
    origin_type: str
    origin_url: str
    origin_filename: str
    status: str
    note: str
    task_ids: tuple[str, ...]
    skipped: tuple[dict, ...]
    created_at: str  # "YYYY-MM-DD HH:MM"

    def to_dict(self) -> dict:
        return {"set_id": self.set_id, "format": self.format,
                "origin_type": self.origin_type, "origin_url": self.origin_url,
                "origin_filename": self.origin_filename, "status": self.status,
                "note": self.note, "task_ids": list(self.task_ids),
                "skipped": [dict(row) for row in self.skipped],
                "created_at": self.created_at}


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not slug:
        raise ValueError("tên bộ bench phải có ít nhất một chữ/số để đặt id")
    return slug


def _check_date(value: str, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} phải là ngày dạng YYYY-MM-DD, nhận được {value!r}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} phải là ngày dạng YYYY-MM-DD, nhận được {value!r}") from None
    if parsed.isoformat() != value:
        raise ValueError(f"{field} phải là ngày dạng YYYY-MM-DD, nhận được {value!r}")
    return value


def _check_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} phải là số nguyên, nhận được {value!r}")
    return value


def _check_axes(axes: object) -> dict[str, float]:
    """A complete eight-axis score map (Kite run only), validated."""
    if not isinstance(axes, dict):
        raise ValueError(f"axes phải là mapping 8 trục, nhận được {type(axes).__name__}")
    missing = [axis for axis in bc.AXES if axis not in axes]
    extra = [axis for axis in axes if axis not in bc.AXES]
    if missing:
        raise ValueError(f"lần chạy bench Kite thiếu trục: {', '.join(missing)}")
    if extra:
        raise ValueError(f"trục không thuộc chuẩn v1: {', '.join(extra)}")
    out: dict[str, float] = {}
    for axis in bc.AXES:
        score = axes[axis]
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            raise ValueError(f"điểm trục {axis!r} phải là số hữu hạn, nhận được {score!r}")
        if not bc.MIN_SCORE <= score <= bc.MAX_SCORE:
            raise ValueError(f"điểm trục {axis!r} phải trong [0, 100], nhận được {score!r}")
        out[axis] = float(score)
    return out


class BenchStore:
    """The Bench page's SQLite store: sets, runs, backup/restore, snapshot."""

    def __init__(self, path: Path | str, *, clock=time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.RLock()  # re-entrant: restore() calls migrate() while holding it
        self._conn = self._connect()
        self.migrate()

    # ------------------------------------------------------------------ setup
    @staticmethod
    def default_path(state_dir: Path | str) -> Path:
        """The store file for a state dir: ``<state>/bench-store.sqlite3``."""
        return Path(state_dir) / STORE_FILENAME

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def migrate(self) -> int:
        """Create the tables if missing; safe to run any number of times.

        Raises ValueError when the file was written by a newer schema
        version than this code knows — it is never downgraded in place.
        """
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError(f"bench store {self.path} là schema v{version}, "
                                 f"bản này chỉ đọc tới v{SCHEMA_VERSION}")
            if version == 0:
                self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                version = SCHEMA_VERSION
            self._conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                               (str(SCHEMA_VERSION),))
        return version

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ sets
    def add_set(self, name: str, kind: str, task_count: int, source: str = "",
                added_at: str | None = None, *, set_id: str | None = None) -> BenchSet:
        """Add a bench set; idempotent by id.

        With no ``set_id`` the id is the slug of ``name``. Calling again
        with the same id returns the stored set UNCHANGED (first write
        wins) — re-adding a set never duplicates it or overwrites it. Use
        :meth:`update_set` to change a stored set.
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tên bộ bench không được rỗng")
        if kind not in KINDS:
            raise ValueError(f"loại bộ bench phải là 'kite' hoặc 'external', nhận được {kind!r}")
        task_count = _check_int(task_count, "task_count")
        if task_count < 0:
            raise ValueError(f"task_count không được âm, nhận được {task_count}")
        if not isinstance(source, str):
            raise ValueError(f"source phải là chuỗi, nhận được {type(source).__name__}")
        added = _check_date(added_at or date.fromtimestamp(self.clock()).isoformat(), "added_at")
        sid = set_id.strip() if isinstance(set_id, str) and set_id.strip() else _slugify(name)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO bench_sets (id, name, kind, task_count, source, added_at, created_ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, name.strip(), kind, task_count, source.strip(), added, self.clock()))
            row = self._conn.execute("SELECT * FROM bench_sets WHERE id = ?", (sid,)).fetchone()
        assert row is not None
        return self._set_from_row(row)

    def update_set(self, set_id: str, *, name: str | None = None, task_count: int | None = None,
                   source: str | None = None) -> BenchSet:
        """Change a stored set's name / task_count / source (kind never changes)."""
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM bench_sets WHERE id = ?", (set_id,)).fetchone()
            if row is None:
                raise ValueError(f"không có bộ bench '{set_id}'")
            values: dict = {}
            if name is not None:
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("tên bộ bench không được rỗng")
                values["name"] = name.strip()
            if task_count is not None:
                task_count = _check_int(task_count, "task_count")
                if task_count < 0:
                    raise ValueError(f"task_count không được âm, nhận được {task_count}")
                values["task_count"] = task_count
            if source is not None:
                if not isinstance(source, str):
                    raise ValueError(f"source phải là chuỗi, nhận được {type(source).__name__}")
                values["source"] = source.strip()
            if values:
                sets = ", ".join(f"{key} = ?" for key in values)
                self._conn.execute(f"UPDATE bench_sets SET {sets} WHERE id = ?",
                                   (*values.values(), set_id))
            row = self._conn.execute("SELECT * FROM bench_sets WHERE id = ?", (set_id,)).fetchone()
        assert row is not None
        return self._set_from_row(row)

    def get_set(self, set_id: str) -> BenchSet | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM bench_sets WHERE id = ?", (set_id,)).fetchone()
        return None if row is None else self._set_from_row(row)

    def list_sets(self) -> list[BenchSet]:
        """Every bench set, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bench_sets ORDER BY created_ts, id").fetchall()
        return [self._set_from_row(row) for row in rows]

    def delete_set(self, set_id: str) -> bool:
        """Delete a set and all its runs (foreign-key cascade)."""
        with self._lock, self._conn:
            return self._conn.execute(
                "DELETE FROM bench_sets WHERE id = ?", (set_id,)).rowcount > 0

    @staticmethod
    def _set_from_row(row: sqlite3.Row) -> BenchSet:
        return BenchSet(id=row["id"], name=row["name"], kind=row["kind"],
                        task_count=row["task_count"], source=row["source"], added_at=row["added_at"])

    # ------------------------------------------------------- set details
    def set_set_detail(self, set_id: str, *, format: str = "", origin_type: str = "",
                       origin_url: str = "", origin_filename: str = "", status: str = "ready",
                       note: str = "", task_ids: tuple[str, ...] | list[str] = (),
                       skipped: tuple[dict, ...] | list[dict] = (),
                       created_at: str = "") -> BenchSetDetail:
        """Store a user-added set's extra fields; idempotent by set id.

        First write wins (like :meth:`add_set`): calling again for the
        same set returns the stored detail unchanged. The set itself must
        already exist — use :meth:`add_set` first.
        """
        if not isinstance(format, str) or not isinstance(origin_type, str) \
                or not isinstance(origin_url, str) or not isinstance(origin_filename, str) \
                or not isinstance(status, str) or not isinstance(note, str) \
                or not isinstance(created_at, str):
            raise ValueError("các trường chi tiết của bộ bench phải là chuỗi")
        if status not in ("ready", "partial", "pending_checkout"):
            raise ValueError(f"status của bộ bench phải là 'ready', 'partial' hoặc "
                             f"'pending_checkout', nhận được {status!r}")
        if isinstance(task_ids, str) or any(not isinstance(t, str) for t in task_ids):
            raise ValueError("task_ids phải là danh sách chuỗi")
        if isinstance(skipped, dict) or any(not isinstance(row, dict) for row in skipped):
            raise ValueError("skipped phải là danh sách mapping")
        with self._lock, self._conn:
            exists = self._conn.execute(
                "SELECT 1 FROM bench_sets WHERE id = ?", (set_id,)).fetchone()
            if exists is None:
                raise ValueError(f"không có bộ bench '{set_id}'; thêm bộ trước rồi mới ghi chi tiết")
            self._conn.execute(
                "INSERT OR IGNORE INTO bench_set_details"
                " (set_id, format, origin_type, origin_url, origin_filename, status, note,"
                "  task_ids_json, skipped_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (set_id, format.strip(), origin_type.strip(), origin_url.strip(),
                 origin_filename.strip(), status, note.strip(), json.dumps(list(task_ids)),
                 json.dumps(list(skipped), ensure_ascii=False), created_at.strip()))
            row = self._conn.execute(
                "SELECT * FROM bench_set_details WHERE set_id = ?", (set_id,)).fetchone()
        assert row is not None
        return self._detail_from_row(row)

    def get_set_detail(self, set_id: str) -> BenchSetDetail | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bench_set_details WHERE set_id = ?", (set_id,)).fetchone()
        return None if row is None else self._detail_from_row(row)

    @staticmethod
    def _detail_from_row(row: sqlite3.Row) -> BenchSetDetail:
        task_ids = json.loads(row["task_ids_json"])
        skipped = json.loads(row["skipped_json"])
        if not isinstance(task_ids, list) or any(not isinstance(t, str) for t in task_ids):
            raise ValueError(f"task_ids đã lưu của bộ '{row['set_id']}' không phải danh sách chuỗi")
        if not isinstance(skipped, list) or any(not isinstance(r, dict) for r in skipped):
            raise ValueError(f"skipped đã lưu của bộ '{row['set_id']}' không phải danh sách mapping")
        return BenchSetDetail(set_id=row["set_id"], format=row["format"],
                              origin_type=row["origin_type"], origin_url=row["origin_url"],
                              origin_filename=row["origin_filename"], status=row["status"],
                              note=row["note"], task_ids=tuple(task_ids),
                              skipped=tuple(skipped), created_at=row["created_at"])

    # ------------------------------------------------------------------ runs
    def record_run(self, set_id: str, ran_at: str, worker: str, correct: int, total: int, *,
                   run_id: str | None = None, axes: dict[str, float] | None = None,
                   criteria_version: str = bc.CRITERIA_VERSION) -> BenchRun:
        """Record one bench run; idempotent by ``run_id``.

        ``pct`` is always ``100 * correct / total`` (one decimal, half-up).
        A Kite set REQUIRES the complete eight axes: ``overall`` is their
        unweighted mean and ``level`` is the Dreyfus level of that overall.
        An external set FORBIDS axes: ``axes``/``overall``/``level`` stay
        ``None``. Calling again with the same ``run_id`` returns the stored
        run UNCHANGED — a re-recorded run is never counted twice.
        """
        ran = _check_date(ran_at, "ran_at")
        if not isinstance(worker, str) or not worker.strip():
            raise ValueError("worker Kaggle không được rỗng")
        correct = _check_int(correct, "correct")
        total = _check_int(total, "total")
        if total < 1:
            raise ValueError(f"total phải >= 1, nhận được {total}")
        if not 0 <= correct <= total:
            raise ValueError(f"correct phải trong [0, {total}], nhận được {correct}")
        if not isinstance(criteria_version, str) or not criteria_version.strip():
            raise ValueError("criteria_version không được rỗng")
        rid = run_id.strip() if isinstance(run_id, str) and run_id.strip() else uuid.uuid4().hex
        pct = bc.round_score(100.0 * correct / total)
        with self._lock, self._conn:
            stored_set = self._conn.execute(
                "SELECT kind FROM bench_sets WHERE id = ?", (set_id,)).fetchone()
            if stored_set is None:
                raise ValueError(f"không có bộ bench '{set_id}'; thêm bộ trước rồi mới ghi lần chạy")
            if stored_set["kind"] == KIND_KITE:
                axis_scores = _check_axes(axes)
                overall = bc.run_overall(axis_scores)
                level = bc.level_for(overall)
                axes_json = json.dumps(axis_scores, ensure_ascii=False, sort_keys=True)
                overall_value = overall
                level_value = None if level is None else level.number
            else:
                if axes is not None:
                    raise ValueError("bộ ngoài (external) không có 8 trục / overall / cấp Dreyfus; "
                                     "chỉ ghi số đúng/tổng và % đạt")
                axes_json, overall_value, level_value = None, None, None
            self._conn.execute(
                "INSERT OR IGNORE INTO bench_runs"
                " (id, set_id, ran_at, worker, correct, total, pct, axes_json, overall, level,"
                "  criteria_version, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, set_id, ran, worker.strip(), correct, total, pct, axes_json,
                 overall_value, level_value, criteria_version.strip(), self.clock()))
            row = self._conn.execute("SELECT * FROM bench_runs WHERE id = ?", (rid,)).fetchone()
        assert row is not None
        return self._run_from_row(row)

    def get_run(self, run_id: str) -> BenchRun | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM bench_runs WHERE id = ?", (run_id,)).fetchone()
        return None if row is None else self._run_from_row(row)

    def list_runs(self, set_id: str | None = None) -> list[BenchRun]:
        """Every run (oldest first), optionally only one set's runs."""
        with self._lock:
            if set_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM bench_runs ORDER BY ran_at, created_ts, id").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM bench_runs WHERE set_id = ? ORDER BY ran_at, created_ts, id",
                    (set_id,)).fetchall()
        return [self._run_from_row(row) for row in rows]

    def delete_run(self, run_id: str) -> bool:
        """Delete one run (a correction, not a rollback — see backup/restore)."""
        with self._lock, self._conn:
            return self._conn.execute(
                "DELETE FROM bench_runs WHERE id = ?", (run_id,)).rowcount > 0

    @staticmethod
    def _run_from_row(row: sqlite3.Row) -> BenchRun:
        axes = None
        if row["axes_json"] is not None:
            axes = _check_axes(json.loads(row["axes_json"]))
        return BenchRun(id=row["id"], set_id=row["set_id"], ran_at=row["ran_at"],
                        worker=row["worker"], correct=row["correct"], total=row["total"],
                        pct=row["pct"], axes=axes, overall=row["overall"], level=row["level"],
                        criteria_version=row["criteria_version"])

    # ------------------------------------------------------- run labels
    def record_run_label(self, label: str, set_id: str, *, set_name: str = "",
                         worker: str = "", model: str = "", started: str = "") -> RunLabel:
        """Record which set a started run belongs to; idempotent by label.

        First write wins: starting the same label again returns the stored
        label unchanged, so a run is never attributed to two sets. A label
        is recorded at run-start time, when no score exists yet — it is
        NOT a scored run (see :meth:`record_run`).
        """
        if not isinstance(label, str) or not label.strip():
            raise ValueError("label của lần chạy không được rỗng")
        if not isinstance(set_id, str) or not set_id.strip():
            raise ValueError("set_id của lần chạy không được rỗng")
        for field, value in (("set_name", set_name), ("worker", worker),
                             ("model", model), ("started", started)):
            if not isinstance(value, str):
                raise ValueError(f"{field} của lần chạy phải là chuỗi, "
                                 f"nhận được {type(value).__name__}")
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO bench_run_labels"
                " (label, set_id, set_name, worker, model, started, created_ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (label.strip(), set_id.strip(), set_name.strip(), worker.strip(),
                 model.strip(), started.strip(), self.clock()))
            row = self._conn.execute(
                "SELECT * FROM bench_run_labels WHERE label = ?", (label.strip(),)).fetchone()
        assert row is not None
        return self._label_from_row(row)

    def get_run_label(self, label: str) -> RunLabel | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bench_run_labels WHERE label = ?", (label,)).fetchone()
        return None if row is None else self._label_from_row(row)

    def list_run_labels(self) -> list[RunLabel]:
        """Every run label, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bench_run_labels ORDER BY created_ts, label").fetchall()
        return [self._label_from_row(row) for row in rows]

    @staticmethod
    def _label_from_row(row: sqlite3.Row) -> RunLabel:
        return RunLabel(label=row["label"], set_id=row["set_id"], set_name=row["set_name"],
                        worker=row["worker"], model=row["model"], started=row["started"])

    # ------------------------------------------------------------------ summary
    def summary_for_set(self, set_id: str) -> dict:
        """What the Bench page shows for one set.

        External set: ``{"runs": n, "mean_pct": ...}`` — no axes, no level.
        Kite set: plus the official summary from ``bench_criteria``
        (mean of the runs of the same criteria version, ``official`` only
        with at least ``MIN_OFFICIAL_RUNS`` runs, ``level_unstable`` when
        the runs straddle a Dreyfus threshold). Runs of another criteria
        version are counted in ``excluded_runs`` and never averaged in.
        """
        bench_set = self.get_set(set_id)
        if bench_set is None:
            raise ValueError(f"không có bộ bench '{set_id}'")
        runs = self.list_runs(set_id)
        summary: dict = {"set": bench_set.to_dict(), "runs": len(runs),
                         "mean_pct": (bc.round_score(sum(r.pct for r in runs) / len(runs))
                                      if runs else None)}
        if bench_set.kind == KIND_KITE:
            records = [{"criteria_version": r.criteria_version, "overall": r.overall}
                       for r in runs]
            official = bc.official_overall(records)
            summary["official"] = official
            summary["levels"] = dreyfus_levels()
        else:
            summary["official"] = None
            summary["levels"] = None
        return summary

    # ------------------------------------------------------------------ snapshot
    def snapshot(self) -> dict:
        """The whole store as plain JSON data (sets + runs + schema version).

        A snapshot carries no ``created_ts``: after a restore, runs that
        share a ``ran_at`` come back ordered by id, not by insertion order.
        Run labels and set details are part of the snapshot too, so a
        restore never silently drops a run's set attribution.
        """
        return {"schema_version": SCHEMA_VERSION,
                "sets": [bench_set.to_dict() for bench_set in self.list_sets()],
                "runs": [run.to_dict() for run in self.list_runs()],
                "labels": [label.to_dict() for label in self.list_run_labels()],
                "set_details": [detail.to_dict()
                                for detail in (self.get_set_detail(s.id) for s in self.list_sets())
                                if detail is not None]}

    def restore_snapshot(self, data: dict) -> dict:
        """Replace the whole content from a snapshot; all-or-nothing.

        The payload is validated IN FULL before anything is deleted, and
        the delete + re-insert runs in one transaction: a bad payload
        raises ValueError and leaves the old data untouched. A run's
        ``axes``/``overall``/``level`` are re-derived from its axes (Kite)
        or forced to ``None`` (external) — a snapshot can never smuggle in
        an overall that does not match its axes. Snapshots written before
        run labels / set details existed (no ``labels`` / ``set_details``
        keys) restore with both empty.
        """
        if not isinstance(data, dict):
            raise ValueError("snapshot phải là mapping")
        if data.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"snapshot là schema v{data.get('schema_version')}, "
                             f"bản này chỉ khôi phục v{SCHEMA_VERSION}")
        raw_sets = data.get("sets")
        raw_runs = data.get("runs")
        if not isinstance(raw_sets, list) or not isinstance(raw_runs, list):
            raise ValueError("snapshot phải có 'sets' và 'runs' là danh sách")
        # Validate everything first, into plain rows — nothing is written yet.
        parsed_sets: list[tuple] = []
        seen_sets: set[str] = set()
        for raw in raw_sets:
            if not isinstance(raw, dict):
                raise ValueError("mỗi bộ trong snapshot phải là mapping")
            sid = raw.get("id")
            if not isinstance(sid, str) or not sid.strip() or sid in seen_sets:
                raise ValueError(f"id bộ trong snapshot không hợp lệ hoặc trùng: {sid!r}")
            seen_sets.add(sid)
            if raw.get("kind") not in KINDS:
                raise ValueError(f"loại bộ bench phải là 'kite' hoặc 'external', nhận được {raw.get('kind')!r}")
            task_count = _check_int(raw.get("task_count"), "task_count")
            if task_count < 0:
                raise ValueError(f"task_count không được âm, nhận được {task_count}")
            if not isinstance(raw.get("name"), str) or not raw["name"].strip():
                raise ValueError("tên bộ bench không được rỗng")
            if not isinstance(raw.get("source"), str):
                raise ValueError("source phải là chuỗi")
            parsed_sets.append((sid, raw["name"].strip(), raw["kind"], task_count,
                                raw["source"].strip(), _check_date(raw.get("added_at"), "added_at")))
        parsed_runs: list[tuple] = []
        seen_runs: set[str] = set()
        for raw in raw_runs:
            if not isinstance(raw, dict):
                raise ValueError("mỗi lần chạy trong snapshot phải là mapping")
            rid = raw.get("id")
            if not isinstance(rid, str) or not rid.strip() or rid in seen_runs:
                raise ValueError(f"id lần chạy trong snapshot không hợp lệ hoặc trùng: {rid!r}")
            seen_runs.add(rid)
            if raw.get("set_id") not in seen_sets:
                raise ValueError(f"lần chạy '{rid}' trỏ tới bộ không có trong snapshot: {raw.get('set_id')!r}")
            kind = next(s[2] for s in parsed_sets if s[0] == raw["set_id"])
            _check_date(raw.get("ran_at"), "ran_at")
            if not isinstance(raw.get("worker"), str) or not raw["worker"].strip():
                raise ValueError("worker Kaggle không được rỗng")
            correct = _check_int(raw.get("correct"), "correct")
            total = _check_int(raw.get("total"), "total")
            if total < 1 or not 0 <= correct <= total:
                raise ValueError(f"lần chạy '{rid}': correct phải trong [0, {total}]")
            pct = bc.round_score(100.0 * correct / total)
            if kind == KIND_KITE:
                axis_scores = _check_axes(raw.get("axes"))
                overall = bc.run_overall(axis_scores)
                level = bc.level_for(overall)
                axes_json = json.dumps(axis_scores, ensure_ascii=False, sort_keys=True)
                overall_value, level_value = overall, None if level is None else level.number
            else:
                if raw.get("axes") is not None or raw.get("overall") is not None \
                        or raw.get("level") is not None:
                    raise ValueError(f"lần chạy '{rid}': bộ ngoài không có axes/overall/level")
                axes_json, overall_value, level_value = None, None, None
            criteria_version = raw.get("criteria_version") or bc.CRITERIA_VERSION
            if not isinstance(criteria_version, str) or not criteria_version.strip():
                raise ValueError("criteria_version không được rỗng")
            parsed_runs.append((rid, raw["set_id"], raw["ran_at"], raw["worker"].strip(),
                                correct, total, pct, axes_json, overall_value, level_value,
                                criteria_version.strip()))
        raw_labels = data.get("labels", [])
        raw_details = data.get("set_details", [])
        if not isinstance(raw_labels, list) or not isinstance(raw_details, list):
            raise ValueError("snapshot phải có 'labels' và 'set_details' là danh sách")
        parsed_labels: list[tuple] = []
        seen_labels: set[str] = set()
        for raw in raw_labels:
            if not isinstance(raw, dict):
                raise ValueError("mỗi nhãn lần chạy trong snapshot phải là mapping")
            label = raw.get("label")
            if not isinstance(label, str) or not label.strip() or label in seen_labels:
                raise ValueError(f"label lần chạy trong snapshot không hợp lệ hoặc trùng: {label!r}")
            seen_labels.add(label)
            # A label may name a built-in set that is not a stored row, so
            # set_id is only checked to be a non-empty string, never
            # required to be in this snapshot's sets.
            if not isinstance(raw.get("set_id"), str) or not raw["set_id"].strip():
                raise ValueError(f"label '{label}' trong snapshot thiếu set_id")
            for field in ("set_name", "worker", "model", "started"):
                if not isinstance(raw.get(field), str):
                    raise ValueError(f"label '{label}' trong snapshot: {field} phải là chuỗi")
            parsed_labels.append((label.strip(), raw["set_id"].strip(), raw["set_name"].strip(),
                                  raw["worker"].strip(), raw["model"].strip(),
                                  raw["started"].strip()))
        parsed_details: list[tuple] = []
        for raw in raw_details:
            if not isinstance(raw, dict):
                raise ValueError("mỗi chi tiết bộ trong snapshot phải là mapping")
            sid = raw.get("set_id")
            if sid not in seen_sets:
                raise ValueError(f"chi tiết bộ '{sid}' trong snapshot trỏ tới bộ không có "
                                 f"trong snapshot")
            for field in ("format", "origin_type", "origin_url", "origin_filename",
                          "note", "created_at"):
                if not isinstance(raw.get(field), str):
                    raise ValueError(f"chi tiết bộ '{sid}' trong snapshot: {field} phải là chuỗi")
            if raw.get("status") not in ("ready", "partial", "pending_checkout"):
                raise ValueError(f"chi tiết bộ '{sid}' trong snapshot: status không hợp lệ: "
                                 f"{raw.get('status')!r}")
            task_ids = raw.get("task_ids")
            skipped = raw.get("skipped")
            if not isinstance(task_ids, list) or any(not isinstance(t, str) for t in task_ids):
                raise ValueError(f"chi tiết bộ '{sid}' trong snapshot: task_ids phải là "
                                 f"danh sách chuỗi")
            if not isinstance(skipped, list) or any(not isinstance(r, dict) for r in skipped):
                raise ValueError(f"chi tiết bộ '{sid}' trong snapshot: skipped phải là "
                                 f"danh sách mapping")
            parsed_details.append((sid, raw["format"].strip(), raw["origin_type"].strip(),
                                   raw["origin_url"].strip(), raw["origin_filename"].strip(),
                                   raw["status"], raw["note"].strip(),
                                   json.dumps(task_ids),
                                   json.dumps(skipped, ensure_ascii=False),
                                   raw["created_at"].strip()))
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM bench_runs")
            self._conn.execute("DELETE FROM bench_set_details")
            self._conn.execute("DELETE FROM bench_run_labels")
            self._conn.execute("DELETE FROM bench_sets")
            now = self.clock()
            self._conn.executemany(
                "INSERT INTO bench_sets (id, name, kind, task_count, source, added_at, created_ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(*row, now) for row in parsed_sets])
            self._conn.executemany(
                "INSERT INTO bench_runs (id, set_id, ran_at, worker, correct, total, pct,"
                " axes_json, overall, level, criteria_version, created_ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(*row, now) for row in parsed_runs])
            self._conn.executemany(
                "INSERT INTO bench_run_labels"
                " (label, set_id, set_name, worker, model, started, created_ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(*row, now) for row in parsed_labels])
            self._conn.executemany(
                "INSERT INTO bench_set_details"
                " (set_id, format, origin_type, origin_url, origin_filename, status, note,"
                "  task_ids_json, skipped_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                parsed_details)
        return self.snapshot()

    # ------------------------------------------------------------------ backup
    def backup(self, dest: Path | str | None = None) -> Path:
        """Copy the live file with SQLite's online backup API.

        Default destination: ``<file>.bak-<YYYYMMDD-HHMMSS>-<8 hex>`` next to
        the store (the random suffix keeps two backups in the same second
        from overwriting each other — a restore takes a pre-restore backup
        that must never clobber the backup it restores from). Returns the
        backup path.
        """
        if dest is None:
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
            dest = self.path.with_name(f"{self.path.name}.bak-{stamp}-{uuid.uuid4().hex[:8]}")
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(dest, timeout=5.0)
            try:
                self._conn.backup(target)
            finally:
                target.close()
        return dest

    def restore(self, backup_path: Path | str) -> Path:
        """Replace the live file with a backup; returns the pre-restore backup.

        The backup is validated first (on a throwaway copy, so the backup
        file itself is never modified): schema version + every set and run
        must parse. Only then is a pre-restore backup taken and the file
        swapped in atomically. To undo a restore, restore the returned
        pre-restore backup.
        """
        backup_path = Path(backup_path)
        if not backup_path.is_file():
            raise ValueError(f"không có file backup '{backup_path}'")
        with tempfile.TemporaryDirectory(prefix="kite-bench-restore-") as tmp:
            probe = Path(tmp) / "probe.sqlite3"
            shutil.copyfile(backup_path, probe)
            checker = BenchStore(probe)
            try:
                checker.snapshot()  # parses every stored row; raises on bad data
            finally:
                checker.close()
        pre_restore = self.backup()
        with self._lock:
            self._conn.close()
            tmp_target = self.path.with_name(f"{self.path.name}.tmp-restore")
            shutil.copyfile(backup_path, tmp_target)
            os.replace(tmp_target, self.path)
            self._conn = self._connect()
            self.migrate()
        return pre_restore
