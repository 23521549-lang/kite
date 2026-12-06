"""State + storage for the Environments page (Môi trường) — DB/state lane only.

What lives here (and nowhere else):

* the ``repos`` table's v3 migration — two additive columns, applied on top of
  ``web.db.Store.migrate()`` (which stays at ``SCHEMA_VERSION = 2`` and is
  never edited by this module):
  ``status`` (``'pending'`` while a URL-only clone is running, ``'ready'``
  after) and ``clone_dir`` (the managed clone's parent folder
  ``<state>/envs/clone-xxx``, empty for a repo registered by local path).
  The migration is idempotent, keeps every existing row, and has a
  documented rollback (see :func:`rollback_environments_migration`).
* the URL-only creation lifecycle: reserve a clone folder, register the row
  as ``pending``, mark it ``ready`` once the clone succeeds, or discard the
  row when the clone fails. The actual ``git clone`` stays in the HTTP layer
  (``app.py`` / ``environments_api.py`` + ``github_env``); this module only
  owns the rows and the folder names.
* delete planning + execution: the guards (active chat sessions, QUEUED /
  LEASED tasks — the same rules ``app.py``'s DELETE route enforces), and the
  exact managed clone folder to remove. Only a path that resolves to
  exactly ``<state>/envs/clone-*/repo`` is ever removed; a repo registered
  by local path is never deleted from disk, and a symlink is never followed.
  The codemap folder (``codemap/<env_id>/``) is left alone on delete.
* read helpers for the page: the codemap node count (read from
  ``codemap/<env_id>/graphify-out/graph.json`` when it exists, ``None`` when
  it does not — never invented), the live repo status (branch / HEAD /
  clean / ``last_sync`` from a ``repo_status`` result plus the
  ``.git/FETCH_HEAD`` mtime), and the session / task counts from the
  scheduler store.

What this module does NOT do: no HTTP routes, no ``git clone`` / ``git pull``,
no edits to ``web/db.py`` or ``store.py`` (both are read-only for this lane),
no cost or lesson counts (those stay in ``app.py``'s ``env_card``, which owns
the journal and the memory stores).

Wiring (for the BE lane — not done here): after ``store.migrate()`` at web
startup, call :func:`ensure_environments_schema` with the same engine.
``Store.migrate()`` rewrites the ``schema_version`` row back to 2 whenever it
differs, so the v3 application must run after every ``migrate()`` call; it is
idempotent, so re-running it on every startup is safe. Back the SQLite file
up (copy ``web.sqlite3`` + its ``-wal``) before the first v3 application.
"""

from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError, NoSuchTableError, SQLAlchemyError

# The web schema's own version stays 2 in db.py; this module owns version 3
# (the two environment columns). If db.py ever gains its own v3, the two
# migrations must be reconciled before either ships.
ENVIRONMENTS_SCHEMA_VERSION = 3
ENV_STATUSES = ("pending", "ready")

_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
_GIT_SCP_RE = re.compile(r"git@[^:/\s]+:[^\s]+")
_CLONE_URL_SCHEMES = ("http", "https", "ssh", "git", "file")
_CLEAN_MARKER = "(không có thay đổi)"
_BUSY_TASK_STATES = ("QUEUED", "LEASED")

__all__ = [
    "ENVIRONMENTS_SCHEMA_VERSION",
    "ENV_STATUSES",
    "EnvironmentDeleteBlocked",
    "apply_environments_migration",
    "ensure_environments_schema",
    "rollback_environments_migration",
    "validate_environment_name",
    "ensure_environment_name_free",
    "public_url",
    "validate_clone_url",
    "reserve_clone_dir",
    "managed_clone_parent",
    "register_pending_environment",
    "mark_environment_ready",
    "discard_pending_environment",
    "environment_row",
    "list_environment_rows",
    "plan_environment_delete",
    "execute_environment_delete",
    "codemap_node_count",
    "fetch_head_mtime",
    "summarize_repo_status",
    "environment_counts",
    "describe_environment",
]


class EnvironmentDeleteBlocked(RuntimeError):
    """An environment delete was refused; ``reasons`` says why (Vietnamese)."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


# ------------------------------------------------------------------ migration
# v2 -> v3: two additive columns on `repos`. Additive only, with defaults, so
# existing rows keep their values and a fresh v2 database migrates the same
# way as one with a hundred environments.
_V3_COLUMNS = (
    ("status", "TEXT NOT NULL DEFAULT 'ready'"),
    ("clone_dir", "TEXT NOT NULL DEFAULT ''"),
)


def _repo_columns(bind) -> set[str]:
    """Column names of ``repos`` on either dialect (``PRAGMA table_info`` is
    SQLite-only syntax; the stack runs the web on Postgres). ``bind`` is an
    engine or a connection. A missing table reads as no columns."""
    try:
        return {column["name"] for column in inspect(bind).get_columns("repos")}
    except NoSuchTableError:
        return set()


def _schema_version(engine) -> int | None:
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT version FROM schema_version")).first()
    except SQLAlchemyError:
        return None
    return None if row is None else int(row[0])


def apply_environments_migration(engine) -> int:
    """Apply the v3 environment columns; return the schema version after.

    Idempotent: a second call (or a call after ``Store.migrate()`` rewrote the
    version row back to 2 — see the module docstring) only re-adds what is
    missing and re-stamps the version. Raises ``RuntimeError`` when the base
    schema is missing (run ``Store.migrate()`` first) or is older than v2, or
    newer than this module knows.
    """
    version = _schema_version(engine)
    if version is None:
        raise RuntimeError("chưa có schema web (chạy Store.migrate() trước khi áp migration v3)")
    if version < 2:
        raise RuntimeError(f"schema web đang ở v{version}, cần v2 trước khi áp migration v3")
    if version > ENVIRONMENTS_SCHEMA_VERSION:
        raise RuntimeError(f"schema web đang ở v{version}, mới hơn migration v3 của module này")
    with engine.begin() as conn:
        existing = _repo_columns(conn)
        for name, ddl in _V3_COLUMNS:
            if name not in existing:
                conn.execute(text(f"ALTER TABLE repos ADD COLUMN {name} {ddl}"))
        if version < ENVIRONMENTS_SCHEMA_VERSION:
            conn.execute(text("UPDATE schema_version SET version = :v"),
                         {"v": ENVIRONMENTS_SCHEMA_VERSION})
    return ENVIRONMENTS_SCHEMA_VERSION


def ensure_environments_schema(engine) -> int:
    """Startup entry point: apply the v3 columns if they are not there yet.

    Call after ``Store.migrate()`` on the same engine, on every startup.
    Safe to re-run: see :func:`apply_environments_migration`.
    """
    return apply_environments_migration(engine)


def rollback_environments_migration(engine) -> int:
    """Undo v3: drop the two columns, stamp the version back to 2.

    Only valid while the schema is at v3; anything else raises
    ``RuntimeError`` instead of guessing. Nothing else is lost: the base
    columns are untouched, and the dropped columns' content is derivable
    (``status`` defaults to ``'ready'``; ``clone_dir`` is the
    ``<state>/envs/clone-*/repo`` parent of the row's ``path`` when the path
    matches that shape, empty otherwise). Still: back the database up
    before rolling back, like before any migration. On SQLite this needs
    >= 3.35 (``DROP COLUMN``); Postgres has always had it.
    """
    version = _schema_version(engine)
    if version != ENVIRONMENTS_SCHEMA_VERSION:
        raise RuntimeError(f"chỉ rollback được schema v{ENVIRONMENTS_SCHEMA_VERSION}, "
                           f"hiện tại là v{version}")
    if engine.dialect.name == "sqlite":
        with engine.connect() as conn:
            sqlite_version = str(conn.execute(text("SELECT sqlite_version()")).scalar_one())
        major, minor, *_ = (int(part) for part in sqlite_version.split("."))
        if (major, minor) < (3, 35):
            raise RuntimeError(f"SQLite {sqlite_version} không có DROP COLUMN (cần >= 3.35)")
    with engine.begin() as conn:
        existing = _repo_columns(conn)
        for name, _ddl in _V3_COLUMNS:
            if name in existing:
                conn.execute(text(f"ALTER TABLE repos DROP COLUMN {name}"))
        conn.execute(text("UPDATE schema_version SET version = 2"))
    return 2


def _require_v3(engine) -> None:
    """Fail fast when a write needs the v3 columns and they are not there."""
    missing = [name for name, _ddl in _V3_COLUMNS if name not in _repo_columns(engine)]
    if missing:
        raise RuntimeError(f"chưa áp migration v3 (thiếu cột {', '.join(missing)}): "
                           "chạy ensure_environments_schema(engine) sau Store.migrate()")


# ------------------------------------------------------------------ validation
# The built-in environment's name: a repo environment may not take it (in any
# case) — two cards called "Default" would make the page lie about which
# environment a session/task belongs to.
RESERVED_ENV_NAMES = frozenset({"default"})


def validate_environment_name(name: Any) -> str:
    """The same name rule ``app.py`` enforces: 1-100 chars of letters, digits,
    ``.``, ``_``, ``-``. Returns the stripped name; raises ``ValueError``.
    ``"."`` and ``".."`` are refused: they are path segments, not names."""
    if not isinstance(name, str):
        raise ValueError("tên môi trường phải là chuỗi")
    cleaned = name.strip()
    if not _NAME_RE.fullmatch(cleaned):
        raise ValueError("tên môi trường chỉ gồm chữ, số, '.', '_', '-' (1-100 ký tự)")
    if cleaned in (".", ".."):
        raise ValueError("tên môi trường không được là '.' hoặc '..'")
    return cleaned


def _duplicate_name_error(name: str) -> IntegrityError:
    """The unique-name failure, shaped like the database's own: the API maps
    ``IntegrityError`` to 409, so a case-variant duplicate must raise the
    same type the exact-case unique constraint raises."""
    return IntegrityError(
        "INSERT INTO repos (name, path, url) VALUES (?, ?, ?)",
        {"name": name},
        Exception(f"UNIQUE constraint failed: repos.name (không phân biệt hoa thường): {name!r}"))


def ensure_environment_name_free(store, name: str) -> None:
    """Refuse a name that is already taken — case-insensitively.

    ``repos.name`` is UNIQUE with the database's binary collation on both
    SQLite and Postgres, so the constraint alone lets ``Praxon`` and
    ``praxon`` coexist as two environments the owner cannot tell apart.
    The name is the environment's identity on the page, so uniqueness is
    case-insensitive here, and the built-in ``Default`` name is reserved.
    Raises ``IntegrityError`` (the API's 409) when the name is taken; the
    database constraint stays as the backstop for an exact-case race.
    """
    key = name.casefold()
    if key in RESERVED_ENV_NAMES:
        raise _duplicate_name_error(name)
    for row in store.repo_rows():
        if str(row["name"]).casefold() == key:
            raise _duplicate_name_error(name)


def public_url(url: str) -> str:
    """A stored repo URL as a response may show it: userinfo stripped.

    New rows cannot carry credentials (every create path validates the
    URL), but a row written before that gate — or by hand — must still
    never echo a password back: readers show the plain
    ``scheme://host/path`` form. An scp-like ``git@host:path`` URL has no
    userinfo to strip (the ``git@`` is the SSH user, not a secret)."""
    if not url:
        return url
    parsed = urlsplit(url)
    if "@" in parsed.netloc:
        return parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]).geturl()
    return url


def validate_clone_url(url: Any) -> str:
    """A clone URL the backends accept: ``https`` / ``http`` / ``ssh`` /
    ``git`` / ``file``, or scp-like ``git@host:owner/repo``. A URL carrying a
    username or password is refused — the PAT lives in its own sealed file,
    never in the URL. Returns the stripped URL; raises ``ValueError``.

    Note: the public-clone backend narrows this further (https / file only);
    the state layer accepts every shape a clone backend can take.
    """
    if not isinstance(url, str):
        raise ValueError("URL clone phải là chuỗi")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 500:
        raise ValueError("URL clone trống hoặc dài quá 500 ký tự")
    if _GIT_SCP_RE.fullmatch(cleaned):
        return cleaned
    parsed = urlsplit(cleaned)
    if parsed.scheme not in _CLONE_URL_SCHEMES:
        raise ValueError(f"URL clone phải có scheme {', '.join(_CLONE_URL_SCHEMES)} "
                         "hoặc dạng git@host:owner/repo")
    if parsed.password:
        raise ValueError("URL không được nhúng credential (dùng PAT riêng)")
    if parsed.scheme in ("http", "https") and (parsed.username or "@" in parsed.netloc):
        raise ValueError("URL không được nhúng credential (dùng PAT riêng)")
    if parsed.scheme in ("http", "https", "ssh", "git") and not parsed.netloc:
        raise ValueError("URL clone thiếu host")
    if not parsed.path.strip("/"):
        raise ValueError(f"URL clone thiếu đường dẫn repo: {cleaned}")
    return cleaned


# ------------------------------------------------------------------ clone folders
def reserve_clone_dir(state_dir: str | Path) -> tuple[Path, Path]:
    """Reserve the folder a URL-only clone will go into — but do not create it
    (the clone step creates it; a failed clone removes it again).

    Returns ``(clone_parent, repo_path)`` =
    ``(<state>/envs/clone-<12 hex>, <state>/envs/clone-<12 hex>/repo)`` — the
    same shape ``app.py``'s ``clone_environment`` uses, so rows written by
    either path agree. Retries on the (practically impossible) uuid collision.
    """
    envs = Path(state_dir) / "envs"
    for _ in range(10):
        parent = envs / f"clone-{uuid.uuid4().hex[:12]}"
        if not parent.exists() and not parent.is_symlink():
            return parent, parent / "repo"
    raise RuntimeError("không đặt được thư mục clone mới sau 10 lần thử")


def managed_clone_parent(state_dir: str | Path, repo_path: str | Path) -> Path | None:
    """The ``clone-<12hex>`` folder of a Kite-managed clone, or ``None``.

    Only a path that resolves to exactly ``<state>/envs/clone-*/repo`` counts:
    anything else (a local repo the owner registered by path, a path outside
    the state dir) is the owner's folder and must never be deleted by an
    environment delete. A symlink anywhere in the resolved chain resolves
    away from the shape, so it never counts either.
    """
    try:
        resolved = Path(repo_path).expanduser().resolve()
    except (OSError, ValueError):
        return None
    if resolved.name != "repo":
        return None
    parent = resolved.parent
    if not parent.name.startswith("clone-"):
        return None
    try:
        if parent.parent != Path(state_dir).expanduser().resolve() / "envs":
            return None
    except (OSError, ValueError):
        return None
    return parent


def _check_managed_parent(state_dir: str | Path, parent: str | Path) -> str | None:
    """``None`` when ``parent`` is a managed clone folder that may be removed,
    else a Vietnamese reason why it must be left alone."""
    candidate = Path(parent).expanduser()
    if candidate.is_symlink():
        return "thư mục clone là symlink, không xóa qua symlink"
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError):
        return "không đọc được đường dẫn thư mục clone"
    if not resolved.name.startswith("clone-"):
        return "thư mục clone không có dạng clone-*"
    try:
        if resolved.parent != Path(state_dir).expanduser().resolve() / "envs":
            return "thư mục clone nằm ngoài <state>/envs"
    except (OSError, ValueError):
        return "không đọc được đường dẫn thư mục clone"
    if (resolved / "repo").is_symlink():
        return "thư mục repo trong clone là symlink, không xóa qua symlink"
    return None


# ------------------------------------------------------------------ URL-only lifecycle
def register_pending_environment(store, *, name: str, url: str,
                                 state_dir: str | Path) -> dict[str, Any]:
    """Register a URL-only environment as ``pending`` and reserve its clone
    folder. The row's ``path`` is the folder the clone will land in
    (``<state>/envs/clone-xxx/repo``) — the caller clones into it, then calls
    :func:`mark_environment_ready`; on clone failure it calls
    :func:`discard_pending_environment` (which drops the row — the caller
    also removes the half-made folder). Raises ``ValueError`` on a bad name
    or URL, ``RuntimeError`` when the v3 migration has not been applied, and
    propagates the unique-name ``IntegrityError`` when the name is taken
    (no folder is created here, so nothing leaks in that case).
    """
    name = validate_environment_name(name)
    url = validate_clone_url(url)
    ensure_environment_name_free(store, name)
    _require_v3(store.engine)
    parent, repo_path = reserve_clone_dir(state_dir)
    repo_id = store.add_repo(name, str(repo_path), url)
    try:
        with store.engine.begin() as conn:
            conn.execute(text("UPDATE repos SET status = 'pending', clone_dir = :d WHERE id = :i"),
                         {"d": str(parent), "i": repo_id})
    except Exception:
        store.drop_repo(repo_id)
        raise
    row = environment_row(store, repo_id)
    assert row is not None
    return row


def mark_environment_ready(store, repo_id: int) -> bool:
    """A pending environment's clone finished: flip it to ``ready``.

    Returns ``True`` only when a ``pending`` row with this id existed; an
    unknown id or an already-ready row returns ``False`` (never raises for
    that — the caller already holds the row, so a missing flip is a no-op,
    not a crash).
    """
    _require_v3(store.engine)
    with store.engine.begin() as conn:
        changed = conn.execute(
            text("UPDATE repos SET status = 'ready' WHERE id = :i AND status = 'pending'"),
            {"i": int(repo_id)}).rowcount
    return changed > 0


def discard_pending_environment(store, repo_id: int) -> bool:
    """Drop a ``pending`` environment's row (clone failed, or the owner
    cancelled before the clone started). Refuses a ``ready`` row — a live
    environment is removed only through :func:`execute_environment_delete`,
    which checks the guards and the clone folder. Returns ``True`` only when
    a ``pending`` row was dropped."""
    _require_v3(store.engine)
    with store.engine.begin() as conn:
        dropped = conn.execute(
            text("DELETE FROM repos WHERE id = :i AND status = 'pending'"),
            {"i": int(repo_id)}).rowcount
    return dropped > 0


# ------------------------------------------------------------------ row reads
def _row_dict(row, *, has_v3: bool) -> dict[str, Any]:
    data = {"id": row.id, "name": row.name, "path": row.path, "url": row.url,
            "description": getattr(row, "description", "") or "",
            "created_at": row.created_at,
            # Pre-migration rows (or a store that never ran v3) read as a
            # ready, path-registered environment — the only shape v2 knows.
            "status": getattr(row, "status", "ready") if has_v3 else "ready",
            "clone_dir": getattr(row, "clone_dir", "") if has_v3 else ""}
    return data


def environment_row(store, repo_id: int) -> dict[str, Any] | None:
    """One environment row with its v3 fields, or ``None`` when unknown.
    Works on a v2 database too (``status`` reads ``'ready'``, ``clone_dir``
    reads ``''``) so readers never break before the migration lands."""
    columns = _repo_columns(store.engine)
    has_v3 = {"status", "clone_dir"} <= columns
    extra = ", status, clone_dir" if has_v3 else ""
    with store.engine.connect() as conn:
        row = conn.execute(
            text(f"SELECT id, name, path, url, description, created_at{extra} "
                 "FROM repos WHERE id = :i"),
            {"i": int(repo_id)}).first()
    return None if row is None else _row_dict(row, has_v3=has_v3)


def list_environment_rows(store) -> list[dict[str, Any]]:
    """All environment rows, by name, with their v3 fields (same v2 fallback
    as :func:`environment_row`)."""
    columns = _repo_columns(store.engine)
    has_v3 = {"status", "clone_dir"} <= columns
    extra = ", status, clone_dir" if has_v3 else ""
    with store.engine.connect() as conn:
        rows = conn.execute(
            text(f"SELECT id, name, path, url, description, created_at{extra} "
                 "FROM repos ORDER BY name")).all()
    return [_row_dict(row, has_v3=has_v3) for row in rows]


# ------------------------------------------------------------------ delete
def plan_environment_delete(store, repo_id: int, state_dir: str | Path,
                            scheduler_store=None) -> dict[str, Any]:
    """What deleting an environment would do, without doing it.

    ``scheduler_store`` is the scheduler store (duck-typed: it needs
    ``list_chat_sessions(status, environment_id)`` and ``list_tasks()``);
    when it is ``None`` the guards are reported as not checked
    (``guards_checked`` is ``False``) and the caller must not execute.
    Raises ``LookupError`` for an unknown id. The plan never invents a
    folder: ``will_remove_clone_dir`` is ``True`` only for a managed clone
    folder (see :func:`managed_clone_parent`); the codemap folder is never
    listed for removal.
    """
    row = environment_row(store, repo_id)
    if row is None:
        raise LookupError(f"không có môi trường {repo_id}")
    env_id = str(row["id"])
    plan: dict[str, Any] = {
        **row, "id": env_id,
        "pat_path": str(Path(state_dir) / "secrets" / f"github_pat_{env_id}"),
        "will_remove_clone_dir": False, "clone_parent": None,
        "clone_dir_unsafe_reason": None,
        "active_sessions": None, "busy_tasks": None,
        "guards_checked": False, "blocked_reasons": [],
    }
    parent: Path | None = None
    if row["clone_dir"]:
        reason = _check_managed_parent(state_dir, row["clone_dir"])
        if reason is None:
            parent = Path(row["clone_dir"]).expanduser().resolve()
        else:
            plan["clone_dir_unsafe_reason"] = reason
    else:
        # Rows written before v3 (or by the current app.py clone path) carry
        # no clone_dir: derive it from the path when it has the managed shape.
        parent = managed_clone_parent(state_dir, row["path"])
    if parent is not None:
        plan["will_remove_clone_dir"] = True
        plan["clone_parent"] = str(parent)
    if row["status"] == "pending":
        # A clone is still writing into the managed folder: deleting now
        # would race the clone (folder removed mid-write, the clone then
        # recreates it as an orphan with no row). The create path discards
        # a pending row itself when the clone fails; a live pending row is
        # deleted only after it turns ready.
        plan["blocked_reasons"].append(
            "môi trường đang clone (pending), chờ clone xong rồi xóa")
    if scheduler_store is not None:
        active = scheduler_store.list_chat_sessions(status="active", environment_id=env_id)
        busy = [t for t in scheduler_store.list_tasks()
                if t.get("environment_id") == env_id and t.get("state") in _BUSY_TASK_STATES]
        plan["active_sessions"] = len(active)
        plan["busy_tasks"] = len(busy)
        plan["guards_checked"] = True
        if active:
            plan["blocked_reasons"].append(
                f"còn {len(active)} session đang mở trong môi trường này")
        if busy:
            plan["blocked_reasons"].append(
                f"còn {len(busy)} task đang chạy trong môi trường này")
    return plan


def execute_environment_delete(store, repo_id: int, state_dir: str | Path,
                               scheduler_store=None) -> dict[str, Any]:
    """Delete an environment: guards first, then the clone folder, then the
    row, then the PAT file (best-effort).

    Raises :class:`EnvironmentDeleteBlocked` when the guards fail or the
    scheduler store was not supplied (fail closed — the caller must pass the
    real scheduler store), ``LookupError`` for an unknown id, and ``OSError``
    when the clone folder cannot be removed (the row is left intact, so the
    delete can be retried). Order matters for retries: the folder goes first,
    so a failure there leaves a consistent row; a failure dropping the row
    after the folder is gone still retries cleanly (the plan then finds no
    folder to remove). Returns ``{"id", "name", "removed_clone_dir",
    "removed_pat"}``; ``removed_clone_dir`` is ``None`` for a path-registered
    environment (its folder is the owner's and is never touched).
    """
    plan = plan_environment_delete(store, repo_id, state_dir, scheduler_store)
    if not plan["guards_checked"]:
        raise EnvironmentDeleteBlocked(
            ["không kiểm được session/task đang mở (thiếu scheduler store)"])
    if plan["blocked_reasons"]:
        raise EnvironmentDeleteBlocked(plan["blocked_reasons"])
    removed_clone_dir: str | None = None
    if plan["will_remove_clone_dir"]:
        parent = Path(plan["clone_parent"])
        if parent.is_dir() and not parent.is_symlink():
            shutil.rmtree(parent)
            removed_clone_dir = str(parent)
        elif parent.exists():
            raise EnvironmentDeleteBlocked(
                [f"thư mục clone không an toàn để xóa: {parent}"])
        # A missing folder means it is already gone: nothing to remove.
    if not store.drop_repo(int(repo_id)):
        raise LookupError(f"không có môi trường {repo_id}")
    removed_pat = False
    try:
        Path(plan["pat_path"]).unlink()
        removed_pat = True
    except FileNotFoundError:
        pass
    except OSError:
        pass  # best-effort: a stale PAT file must not block the delete
    return {"id": plan["id"], "name": plan["name"],
            "removed_clone_dir": removed_clone_dir, "removed_pat": removed_pat}


# ------------------------------------------------------------------ codemap nodes
def codemap_node_count(state_dir: str | Path, env_id: str) -> int | None:
    """Number of codemap nodes for one environment — the count the page shows.

    Reads ``<state>/codemap/<env_id>/graphify-out/graph.json`` through
    ``CodeGraph`` (the same loader ``env_context.codemap_status`` uses, so
    this number always agrees with the Context tab's symbol total).
    Returns ``None`` when the graph does not exist or cannot be read — a
    missing graph means "no number yet", never zero and never a guess.
    Raises ``ValueError`` for an ``env_id`` that is not a plain path segment.
    """
    from ..codemap import CodeGraph
    from .env_context import codemap_dir

    graph_path = codemap_dir(state_dir, env_id) / "graphify-out" / "graph.json"
    graph = CodeGraph.load(graph_path)
    return None if graph is None else len(graph.symbols)


# ------------------------------------------------------------------ live repo status
def _git_dir(repo_path: str | Path) -> Path | None:
    """The ``.git`` dir of a repo, following a ``gitdir:`` pointer file
    (worktrees) when that is what ``.git`` is. ``None`` when there is none."""
    dotgit = Path(repo_path) / ".git"
    try:
        if dotgit.is_dir():
            return dotgit
        if dotgit.is_file():
            first = dotgit.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            if first and first[0].startswith("gitdir:"):
                target = Path(first[0][len("gitdir:"):].strip())
                if not target.is_absolute():
                    target = Path(repo_path) / target
                return target if target.is_dir() else None
    except OSError:
        return None
    return None


def fetch_head_mtime(repo_path: str | Path | None) -> float | None:
    """``.git/FETCH_HEAD``'s mtime — the last fetch/sync the page shows as
    ``last_sync``. ``None`` when the repo has no ``FETCH_HEAD`` (never
    fetched, or not a repo at all)."""
    if not repo_path:
        return None
    gitdir = _git_dir(repo_path)
    if gitdir is None:
        return None
    fetch_head = gitdir / "FETCH_HEAD"
    try:
        return fetch_head.stat().st_mtime if fetch_head.is_file() else None
    except OSError:
        return None


def summarize_repo_status(repo_status: dict[str, Any] | None,
                          repo_path: str | Path | None) -> dict[str, Any]:
    """The live fields of an environment card, from one ``repo_status``
    result (``KiteOps.repo_status``: ``branch`` / ``head`` / ``changes`` /
    ``recent_commits``) plus the ``FETCH_HEAD`` mtime on disk.

    ``clean`` follows ``app.py``'s ``env_card`` rule — ``True`` only when
    ``changes`` is exactly ``"(không có thay đổi)"`` — except that a result
    with no ``changes`` key at all reads ``None`` (unknown), not ``False``.
    A ``None`` status (the repo could not be read) leaves branch / head /
    clean unknown but still reports ``last_sync`` from disk when there is one.
    """
    status = repo_status or {}
    changes = status.get("changes")
    clean = None if changes is None else changes == _CLEAN_MARKER
    commits = [line for line in (status.get("recent_commits") or "").splitlines()
               if line.strip()]
    return {"branch": status.get("branch"), "head": status.get("head"),
            "clean": clean, "last_sync": fetch_head_mtime(repo_path),
            "recent_commits": commits}


def environment_counts(scheduler_store, env_id: str | int) -> dict[str, int | None]:
    """Active chat sessions + tasks of one environment, from the scheduler
    store (``chat_sessions`` + ``tasks.environment_id``). ``None`` counts
    when no store was supplied — "no data", not zero."""
    if scheduler_store is None:
        return {"session_count": None, "task_count": None}
    env = str(env_id)
    sessions = scheduler_store.list_chat_sessions(status="active", environment_id=env)
    tasks = [t for t in scheduler_store.list_tasks()
             if t.get("environment_id") == env]
    return {"session_count": len(sessions), "task_count": len(tasks)}


def describe_environment(row: dict[str, Any], *, state_dir: str | Path | None = None,
                         session_count: int | None = None,
                         task_count: int | None = None,
                         codemap_nodes: int | None = None,
                         repo_status: dict[str, Any] | None = None) -> dict[str, Any]:
    """One environment card from its row plus the pieces the page reads
    elsewhere: counts, the codemap node count, and the live repo status.

    Keys mirror ``app.py``'s ``env_card`` where this layer owns them
    (``branch`` / ``head`` / ``clean`` / ``last_sync`` / ``recent_commits`` /
    ``session_count`` / ``task_count``), plus ``status``, ``clone_dir``,
    ``managed_clone`` and ``codemap_nodes``. ``cost_usd`` /
    ``spend_month_usd`` / ``lesson_count`` are intentionally absent — the
    journal and the memory stores behind them belong to ``app.py``.
    A ``None`` count or ``codemap_nodes`` means "no data yet", never zero.
    ``managed_clone`` is ``True`` when the row records a clone folder, or
    when ``state_dir`` is given and the path has the managed shape.
    """
    managed = bool(row.get("clone_dir"))
    if not managed and state_dir is not None and row.get("path"):
        managed = managed_clone_parent(state_dir, row["path"]) is not None
    card: dict[str, Any] = {
        "id": str(row["id"]), "name": row["name"], "path": row["path"],
        "url": row["url"], "kind": "github" if row["url"] else "local",
        "description": row.get("description") or "",
        "status": row.get("status", "ready"), "clone_dir": row.get("clone_dir", ""),
        "created_at": row.get("created_at"),
        "managed_clone": managed, "session_count": session_count,
        "task_count": task_count, "codemap_nodes": codemap_nodes,
    }
    card.update(summarize_repo_status(repo_status, row["path"] or None))
    return card
