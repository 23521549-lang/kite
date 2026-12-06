"""Chat page state (DB + files) — kế hoạch .md, báo cáo thư ký, ngữ cảnh 3 tầng,
lựa chọn Agent trưởng theo worker.

CHỈ ĐỌC các bảng đã có (``chat_sessions``, ``chat_session_moves``, ``tasks``,
``workers``, ``schedules``); KHÔNG sửa ``store.py`` hay ``web/db.py``. Mọi bảng
mới đều sống trong cùng file scheduler SQLite (``<state_dir>/scheduler.sqlite3``)
và chỉ được tạo ở đây:

- ``chat_session_lead`` — worker đã chọn làm Agent trưởng cho một session
  (``kite_session_id`` -> ``worker_id`` + ``model_id`` tùy chọn).
- ``chat_context_snapshots`` — một lần đo ngữ cảnh 3 tầng của một session
  (repo / session / task, token ước lượng, so với trần).
- ``chat_store_meta`` — ``schema_version`` của riêng module này.

Áp dụng (idempotent, không mất dữ liệu — chỉ ``CREATE TABLE IF NOT EXISTS``
+ ``ALTER TABLE`` bổ sung cột thiếu, theo đúng mẫu của ``store.py`` và
``schedules.py``)::

    from poc.kaggle_worker.web.chat_store import migrate
    migrate(Path(state_dir) / "scheduler.sqlite3")  # -> 1

Rút lui (chỉ mất lựa chọn Agent trưởng + các snapshot ngữ cảnh đã đo; các
bảng ``chat_sessions`` / ``tasks`` / ``schedules`` và mọi file kế hoạch /
báo cáo đều nguyên vẹn)::

    from poc.kaggle_worker.web.chat_store import rollback
    rollback(Path(state_dir) / "scheduler.sqlite3")

Hiện trạng được GIỮ NGUYÊN (không thay đổi ở đây, chỉ đọc để kiểm chứng):

- Session sống trong ``chat_sessions`` (``kite_session_id``, ``environment_id``,
  ``kind``, ``status``); archive chỉ đổi ``status`` thành ``archived`` (row
  giữ lại), còn delete là XÓA CỨNG từ 3d (``store.delete_chat_session`` xóa
  row + moves + ``session_copies`` + hai bảng của module này trong một
  transaction, task giữ row nhưng gỡ ``chat_session_id``; phiên còn task
  QUEUED/LEASED bị chặn 409; thư mục phiên + bản sao repo do route DELETE
  trong ``app.py`` xóa; row ``deleted`` chỉ còn ở DB cũ trước 3d); session
  gắn env lúc tạo,
  chỉ Default được chuyển một chiều sang env repo (xem ``record_session_move``
  trong ``store.py`` và route ``/api/chat/sessions/.../move`` trong ``app.py``).
- Task gắn ``environment_id`` + ``chat_session_id`` + ``main_repo`` (bảng
  ``tasks``).
- Kế hoạch .md + lịch chạy lặp sống trong ``schedules`` (``schedules.py``:
  ``ScheduleStore`` — ``plan_path``, ``kind`` once/daily/weekly, ``run_at``
  HH:MM Asia/Bangkok, ``weekdays`` ISO 1..7, ``last_run``,
  ``last_run_task_ids``). Module này chỉ GHÉP thêm thông tin file .md
  (tồn tại / kích thước) vào từng lịch — không sở hữu bảng đó.
- Báo cáo thư ký 00:00 sống dưới ``<state_dir>/secretary/reports/YYYY-MM-DD.md``
  (``secretary.py`` sở hữu file + builder). Module này chỉ đọc lại qua
  ``list_reports`` / ``load_report`` của nó.

Ngữ cảnh 3 tầng (luật đã duyệt 29/11, chưa có code đo thật trước module này):

- Tầng 1 repo: file ``.kite.md`` ở gốc repo (chưa có code nào khác đọc nó).
- Tầng 2 session: file text trong thư mục session
  (``<state_dir>/chat-sessions/<kite_session_id>``).
- Tầng 3 task: ``payload_json`` của các task có ``chat_session_id`` này.
- Trần ngữ cảnh: 32.000 token. Token ở đây là ƯỚC LƯỢNG ``ceil(chars / 4)``
  (không phải tokenizer thật của model) — mọi snapshot đều ghi rõ
  ``method`` để không ai đọc nhầm thành số đo tokenizer. Khi một tầng
  không có dữ liệu thật (không có file ``.kite.md``, thư mục session trống,
  không có task), tầng đó ghi 0 kèm cờ ``*_has_* = False`` và snapshot ghi
  ``has_real_data = False`` khi cả ba tầng đều trống — trang Chat phải hiện
  "chưa có dữ liệu thật" thay vì hiện 0 token như một số đo.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import json
import math
import sqlite3
import threading
import time
from typing import Callable, Iterator

from .. import secretary as _secretary
from ..store import StoreError

SCHEMA_VERSION = 1

#: Trần ngữ cảnh cho một session chat (luật 4 tầng đã duyệt 29/11).
CONTEXT_CAP_TOKENS = 32_000
#: Số ký tự ước tính cho một token (ước lượng, KHÔNG phải tokenizer thật).
CHARS_PER_TOKEN = 4
CONTEXT_METHOD = "estimate: ceil(chars / 4); not a model tokenizer"
#: Hậu tố file text được đếm vào tầng session (lịch sử chat của OpenCode
#: không nằm trên đĩa — chỉ đếm file text thật có trong thư mục session).
_SESSION_TEXT_SUFFIXES = frozenset({".md", ".json", ".txt"})

_CHAT_STORE_TABLES = ("chat_session_lead", "chat_context_snapshots", "chat_store_meta")


def estimate_tokens(chars: int) -> int:
    """Ước lượng token từ số ký tự (xem ``CONTEXT_METHOD``)."""
    if chars <= 0:
        return 0
    return math.ceil(chars / CHARS_PER_TOKEN)


class ChatStore:
    """Bảng riêng của trang Chat trong file scheduler SQLite.

    Mở kết nối riêng tới cùng file như ``SQLiteSchedulerStore`` /
    ``ScheduleStore`` (``BEGIN IMMEDIATE``, busy timeout) — ba class không
    chia sẻ connection, SQLite tự serialise ghi.
    """

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.path, timeout=10.0, check_same_thread=False, isolation_level=None
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA busy_timeout = 10000")
        self._initialize_schema()

    # ------------------------------------------------------------------ schema
    def _initialize_schema(self) -> None:
        with self._lock:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_session_lead (
                    kite_session_id TEXT PRIMARY KEY,
                    worker_id TEXT NOT NULL,
                    model_id TEXT,
                    set_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_context_snapshots (
                    id INTEGER PRIMARY KEY,
                    kite_session_id TEXT NOT NULL,
                    measured_at REAL NOT NULL,
                    repo_tokens INTEGER NOT NULL,
                    session_tokens INTEGER NOT NULL,
                    task_tokens INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    cap_tokens INTEGER NOT NULL,
                    repo_has_file INTEGER NOT NULL,
                    session_has_data INTEGER NOT NULL,
                    task_count INTEGER NOT NULL,
                    method TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chat_context_snapshots_by_session
                    ON chat_context_snapshots(kite_session_id, measured_at, id);
                CREATE TABLE IF NOT EXISTS chat_store_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            for table, columns in {
                "chat_session_lead": {
                    "worker_id": "TEXT NOT NULL",
                    "model_id": "TEXT",
                    "set_at": "REAL NOT NULL",
                    "updated_at": "REAL NOT NULL",
                },
                "chat_context_snapshots": {
                    "repo_tokens": "INTEGER NOT NULL",
                    "session_tokens": "INTEGER NOT NULL",
                    "task_tokens": "INTEGER NOT NULL",
                    "total_tokens": "INTEGER NOT NULL",
                    "cap_tokens": "INTEGER NOT NULL",
                    "repo_has_file": "INTEGER NOT NULL",
                    "session_has_data": "INTEGER NOT NULL",
                    "task_count": "INTEGER NOT NULL",
                    "method": "TEXT NOT NULL",
                },
            }.items():
                existing = {
                    row["name"]
                    for row in self._connection.execute(f"PRAGMA table_info({table})").fetchall()
                }
                for name, decl in columns.items():
                    if name not in existing:
                        self._connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            self._connection.execute(
                "INSERT INTO chat_store_meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def __enter__(self) -> ChatStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._connection is None:
                raise StoreError("chat store is closed")
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
            except Exception:
                self._connection.rollback()
                raise
            else:
                self._connection.commit()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _require_id(value: str, name: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
        return value.strip()

    def _active_session(self, db: sqlite3.Connection, kite_session_id: str) -> sqlite3.Row:
        """Row ``chat_sessions`` đang active, hoặc lỗi rõ ràng (bảng chưa có /
        session không có / session đã archive/delete — chọn Agent trưởng hay đo
        ngữ cảnh cho session đã đóng đều vô nghĩa)."""
        try:
            row = db.execute(
                "SELECT * FROM chat_sessions WHERE kite_session_id = ?", (kite_session_id,)
            ).fetchone()
        except sqlite3.Error as error:
            raise StoreError(f"could not read chat_sessions: {error}") from error
        if row is None:
            raise StoreError(f"chat session {kite_session_id} does not exist")
        if row["status"] != "active":
            raise StoreError(
                f"chat session {kite_session_id} is {row['status']}, not active")
        return row

    def _worker(self, db: sqlite3.Connection, worker_id: str) -> sqlite3.Row:
        try:
            row = db.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
        except sqlite3.Error as error:
            raise StoreError(f"could not read workers: {error}") from error
        if row is None:
            raise StoreError(f"worker {worker_id} is not registered")
        return row

    # ------------------------------------------------------- Agent trưởng (lead)
    def set_lead_worker(self, kite_session_id: str, worker_id: str,
                        model_id: str | None = None) -> dict[str, object]:
        """Chọn Agent trưởng cho một session theo worker (ghi đè lựa chọn cũ).

        Chỉ chấp nhận worker đã đăng ký + đang bật (``enabled = 1``); khi cho
        ``model_id`` thì model phải nằm trong ``model_ids_json`` của worker đó.
        Session phải đang ``active``. Lựa chọn chỉ lưu ở đây — việc
        ``_write_session_files`` trong ``app.py`` dùng model nào khi tạo
        session vẫn do app.py quyết, chưa nối vào bảng này (xem báo cáo lane).
        """
        kite_session_id = self._require_id(kite_session_id, "kite_session_id")
        worker_id = self._require_id(worker_id, "worker_id")
        if model_id is not None:
            model_id = self._require_id(model_id, "model_id")
        now = self.clock()
        with self._transaction() as db:
            self._active_session(db, kite_session_id)
            worker = self._worker(db, worker_id)
            if not worker["enabled"]:
                raise StoreError(f"worker {worker_id} is disabled")
            if model_id is not None:
                models = json.loads(worker["model_ids_json"] or "[]")
                if model_id not in models:
                    raise StoreError(
                        f"worker {worker_id} does not serve model {model_id}")
            db.execute(
                "INSERT INTO chat_session_lead "
                "(kite_session_id, worker_id, model_id, set_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(kite_session_id) DO UPDATE SET "
                "worker_id = excluded.worker_id, model_id = excluded.model_id, "
                "updated_at = excluded.updated_at",
                (kite_session_id, worker_id, model_id, now, now),
            )
        lead = self.get_lead_worker(kite_session_id)
        assert lead is not None
        return lead

    def get_lead_worker(self, kite_session_id: str) -> dict[str, object] | None:
        """Worker đã chọn làm Agent trưởng cho session, hoặc None (chưa chọn)."""
        with self._lock:
            if self._connection is None:
                raise StoreError("chat store is closed")
            row = self._connection.execute(
                "SELECT * FROM chat_session_lead WHERE kite_session_id = ?",
                (self._require_id(kite_session_id, "kite_session_id"),),
            ).fetchone()
        if row is None:
            return None
        return {"kite_session_id": row["kite_session_id"], "worker_id": row["worker_id"],
                "model_id": row["model_id"], "set_at": row["set_at"],
                "updated_at": row["updated_at"]}

    def clear_lead_worker(self, kite_session_id: str) -> bool:
        """Bỏ lựa chọn Agent trưởng của session (chỉ xóa row lead, session
        và task không bị đụng tới). True khi đã có lựa chọn để bỏ."""
        with self._transaction() as db:
            cursor = db.execute(
                "DELETE FROM chat_session_lead WHERE kite_session_id = ?",
                (self._require_id(kite_session_id, "kite_session_id"),),
            )
            return cursor.rowcount > 0

    # ------------------------------------------------------- ngữ cảnh 3 tầng
    def _task_payloads(self, db: sqlite3.Connection, kite_session_id: str) -> list[str]:
        """``payload_json`` của mọi task gắn session này (bảng ``tasks`` có thể
        chưa có cột ``chat_session_id`` trên DB tiền-Gói-2 -> coi như 0 task)."""
        try:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)").fetchall()}
            if "chat_session_id" not in columns:
                return []
            rows = db.execute(
                "SELECT payload_json FROM tasks WHERE chat_session_id = ?",
                (kite_session_id,),
            ).fetchall()
        except sqlite3.Error:
            return []
        return [row["payload_json"] or "" for row in rows]

    def record_context_snapshot(
        self, kite_session_id: str, *, repo_path: str | Path | None = None,
        session_dir: str | Path | None = None, task_payloads: list[str] | None = None,
        now: float | None = None,
    ) -> dict[str, object]:
        """Đo 3 tầng rồi lưu một snapshot (không ghi đè snapshot cũ — lịch sử
        đo còn lại để trang Chat vẽ xu hướng). ``task_payloads`` để None thì
        tự đọc bảng ``tasks``; truyền tường minh khi caller đã đọc task rồi."""
        kite_session_id = self._require_id(kite_session_id, "kite_session_id")
        measured_at = self.clock() if now is None else now
        with self._transaction() as db:
            self._active_session(db, kite_session_id)
            payloads = self._task_payloads(db, kite_session_id) if task_payloads is None \
                else list(task_payloads)
        measurement = measure_context(
            repo_path=repo_path, session_dir=session_dir, task_payloads=payloads)
        with self._transaction() as db:
            cursor = db.execute(
                "INSERT INTO chat_context_snapshots (kite_session_id, measured_at, repo_tokens, "
                "session_tokens, task_tokens, total_tokens, cap_tokens, repo_has_file, "
                "session_has_data, task_count, method) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (kite_session_id, measured_at, measurement["repo_tokens"],
                 measurement["session_tokens"], measurement["task_tokens"],
                 measurement["total_tokens"], measurement["cap_tokens"],
                 int(measurement["repo_has_file"]), int(measurement["session_has_data"]),
                 measurement["task_count"], CONTEXT_METHOD),
            )
            snapshot_id = cursor.lastrowid
        return {"id": snapshot_id, "kite_session_id": kite_session_id,
                "measured_at": measured_at, **measurement}

    def latest_context_snapshot(self, kite_session_id: str) -> dict[str, object] | None:
        """Snapshot mới nhất của session, hoặc None (chưa đo lần nào)."""
        snapshots = self.list_context_snapshots(kite_session_id, limit=1)
        return snapshots[0] if snapshots else None

    def list_context_snapshots(self, kite_session_id: str,
                               limit: int = 20) -> list[dict[str, object]]:
        with self._lock:
            if self._connection is None:
                raise StoreError("chat store is closed")
            rows = self._connection.execute(
                "SELECT * FROM chat_context_snapshots WHERE kite_session_id = ? "
                "ORDER BY measured_at DESC, id DESC LIMIT ?",
                (self._require_id(kite_session_id, "kite_session_id"),
                 max(1, int(limit))),
            ).fetchall()
        return [_snapshot_from_row(row) for row in rows]


def _snapshot_from_row(row: sqlite3.Row) -> dict[str, object]:
    total = row["total_tokens"] or 0
    return {
        "id": row["id"], "kite_session_id": row["kite_session_id"],
        "measured_at": row["measured_at"], "repo_tokens": row["repo_tokens"],
        "session_tokens": row["session_tokens"], "task_tokens": row["task_tokens"],
        "total_tokens": total, "cap_tokens": row["cap_tokens"],
        "over_cap": total > (row["cap_tokens"] or 0),
        "repo_has_file": bool(row["repo_has_file"]),
        "session_has_data": bool(row["session_has_data"]),
        "task_count": row["task_count"],
        "has_real_data": bool(row["repo_has_file"] or row["session_has_data"]
                              or row["task_count"]),
        "method": row["method"],
        "share": {
            "repo": (row["repo_tokens"] / total) if total else 0.0,
            "session": (row["session_tokens"] / total) if total else 0.0,
            "task": (row["task_tokens"] / total) if total else 0.0,
        },
    }


def measure_context(*, repo_path: str | Path | None = None,
                    session_dir: str | Path | None = None,
                    task_payloads: list[str] | None = None) -> dict[str, object]:
    """Đo thuần (không chạm DB): 3 tầng ngữ cảnh của một session.

    - repo: file ``.kite.md`` ở gốc ``repo_path`` (không có file -> 0 token,
      ``repo_has_file = False``; file có nhưng rỗng cũng tính là có file).
    - session: tổng ký tự các file text (``.md``/``.json``/``.txt``, bỏ qua
      ``.git`` và file đọc lỗi) trong ``session_dir``.
    - task: tổng ký tự ``payload_json`` của task (caller truyền vào).
    Token = ước lượng ``ceil(chars / 4)``; tổng so với trần 32.000.
    """
    repo_chars = 0
    repo_has_file = False
    repo_file: Path | None = None
    if repo_path is not None:
        repo_file = Path(repo_path) / ".kite.md"
        try:
            repo_chars = len(repo_file.read_text(encoding="utf-8", errors="replace"))
            repo_has_file = True
        except (OSError, ValueError):
            repo_chars, repo_has_file = 0, False
    session_chars = 0
    session_files = 0
    if session_dir is not None:
        root = Path(session_dir)
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if not path.is_file() or ".git" in path.parts:
                    continue
                if path.suffix.lower() not in _SESSION_TEXT_SUFFIXES:
                    continue
                try:
                    chars = len(path.read_text(encoding="utf-8", errors="replace"))
                except (OSError, ValueError):
                    continue
                session_chars += chars
                session_files += 1
    payloads = list(task_payloads or [])
    task_chars = sum(len(payload or "") for payload in payloads)
    repo_tokens = estimate_tokens(repo_chars)
    session_tokens = estimate_tokens(session_chars)
    task_tokens = estimate_tokens(task_chars)
    total = repo_tokens + session_tokens + task_tokens
    return {
        "repo_chars": repo_chars, "repo_tokens": repo_tokens,
        "repo_has_file": repo_has_file,
        "repo_path": str(repo_file) if repo_file is not None else None,
        "session_chars": session_chars, "session_tokens": session_tokens,
        "session_files": session_files,
        "session_has_data": session_files > 0 and session_chars > 0,
        "task_chars": task_chars, "task_tokens": task_tokens,
        "task_count": len(payloads),
        "total_tokens": total, "cap_tokens": CONTEXT_CAP_TOKENS,
        "over_cap": total > CONTEXT_CAP_TOKENS,
        "has_real_data": repo_has_file or (session_files > 0 and session_chars > 0)
        or len(payloads) > 0,
        "method": CONTEXT_METHOD,
        "share": {
            "repo": (repo_tokens / total) if total else 0.0,
            "session": (session_tokens / total) if total else 0.0,
            "task": (task_tokens / total) if total else 0.0,
        },
    }


# ------------------------------------------------------------------ kế hoạch .md
def resolve_plan_path(plan_path: str, state_dir: str | Path) -> Path:
    """Đường dẫn file .md của một kế hoạch: tuyệt đối giữ nguyên, tương đối
    tính từ ``state_dir`` (``ScheduleStore.create`` chấp nhận cả hai dạng,
    vd ``plans/b.md`` trong test Gói 4)."""
    path = Path(plan_path)
    return path if path.is_absolute() else Path(state_dir) / path


def list_chat_plans(schedule_store, *, state_dir: str | Path) -> list[dict[str, object]]:
    """Mọi kế hoạch .md + lịch chạy của nó, cho trang Chat (chỉ đọc).

    Mỗi mục = ``Schedule.to_dict()`` + ``plan_file`` (đường dẫn đã resolve,
    tồn tại hay không, kích thước, mtime) + ``last_run`` đã có sẵn trong
    dict lịch. ``schedule_store`` là một ``ScheduleStore`` đã mở (caller
    sở hữu vòng đời của nó, như ``schedules_api`` làm).
    """
    state_dir = Path(state_dir)
    plans: list[dict[str, object]] = []
    for schedule in schedule_store.list():
        resolved = resolve_plan_path(schedule.plan_path, state_dir)
        try:
            stat = resolved.stat()
            plan_file: dict[str, object] = {"path": str(resolved), "exists": True,
                                            "size": stat.st_size, "mtime": stat.st_mtime}
        except OSError:
            plan_file = {"path": str(resolved), "exists": False, "size": None,
                         "mtime": None}
        item = schedule.to_dict()
        item["plan_file"] = plan_file
        plans.append(item)
    return plans


# ------------------------------------------------------------------ báo cáo thư ký
def list_secretary_reports(state_dir: str | Path) -> list[dict]:
    """Báo cáo thư ký 00:00 theo ngày (mới nhất trước) — đọc lại từ
    ``secretary.list_reports``; file thật nằm ở
    ``<state_dir>/secretary/reports/YYYY-MM-DD.md``."""
    return _secretary.list_reports(state_dir)


def load_secretary_report(state_dir: str | Path, day: str) -> str | None:
    """Markdown của báo cáo một ngày (``YYYY-MM-DD``), hoặc None khi không
    có file / ngày không hợp lệ — đọc lại từ ``secretary.load_report``."""
    return _secretary.load_report(state_dir, day)


# ------------------------------------------------------------------ áp dụng / rút lui
def migrate(path: Path) -> int:
    """Tạo bảng của module này trên file scheduler SQLite (idempotent: chạy
    lại lần 2 không đổi gì, không mất dữ liệu). Trả về ``SCHEMA_VERSION``."""
    store = ChatStore(Path(path))
    try:
        return SCHEMA_VERSION
    finally:
        store.close()


def rollback(path: Path) -> list[str]:
    """Xóa CHỈ ba bảng của module này khỏi file scheduler SQLite.

    Lựa chọn Agent trưởng + snapshot ngữ cảnh đã đo sẽ mất (đo lại / chọn
    lại được); ``chat_sessions``, ``tasks``, ``schedules`` và mọi file
    kế hoạch / báo cáo đều không bị đụng tới.
    """
    db = sqlite3.connect(Path(path), timeout=10.0, isolation_level=None)
    try:
        dropped = []
        for table in _CHAT_STORE_TABLES:
            db.execute(f"DROP TABLE IF EXISTS {table}")
            dropped.append(table)
        return dropped
    finally:
        db.close()
