"""Connect page state (trang Connect): the SQLite store for MCP servers, skills, platforms and their
security scans. Written by Huỳnh Ngọc Thuận (23521549-lang).

What this is
------------
One file, ``<state_dir>/connect/connect.sqlite3``, holding the state the Connect page shows:

* **MCP** — kind (``local`` | ``source`` | ``package`` | ``remote``), command / URL / package,
  parameters, environment variables, the tool list a ``tools/list`` probe saw, the
  connection status (``unknown`` | ``ok`` | ``failed``), and enabled/disabled.
* **Skill** — source folder, name, description, version, status (derived, see below).
* **Platform** (công cụ: GitHub, ntfy, Drive, Docs, ...) — platform id, API address, status.
  An API key is NEVER stored here and never in plaintext: it goes through
  :func:`poc.kaggle_worker.web.workers.write_secret` with the web :class:`Sealer`
  (AES-256-GCM, key in a 0600 file), into its own file
  ``<state_dir>/secrets/connect_platform_<id>`` — the same convention the remote-MCP
  Authorization token uses (``connect_mcp_<id>``). The store keeps only the file
  reference (``api_key_ref``) and a ``has_api_key`` flag. Reading a key back needs the
  same sealer; without one the operation fails closed.
* **Scan** (kết quả quét bảo mật, kèm từng mục) — scan date (``scanned_at``, ISO UTC),
  the version that was scanned (``scanned_version``), the scanner name + version,
  the verdict ``safe`` (An toàn) | ``warning`` (Cảnh báo) + the findings detail, and
  ``code_hash`` — the SHA-256 of the code that was scanned, so a later hash of the
  current code tells whether the code changed since the scan
  (:meth:`ConnectStore.scan_is_stale`).

What this is NOT
----------------
* It does **not** replace the live registry ``<state_dir>/connect/tools.json`` that
  ``poc.kaggle_worker.web.connect`` (the API routes) and ``poc.kaggle_worker.connect``
  (the scan engine) read and write today — but it is now the source the new
  router ``poc.kaggle_worker.web.connect_api`` reads and writes: every route of
  that router goes through this store (see :meth:`ConnectStore.merged_registry`
  and :meth:`ConnectStore.sync_to_registry`, which keep ``tools.json`` as a
  read-compat mirror so the old routes, the inventory and the chat merge keep
  working). The old routes still write ``tools.json`` directly; this store
  adopts their results via :meth:`ConnectStore.sync_from_registry`, and the
  old delete routes also drop the store row so a deleted item is never
  mirrored back. Moving the old routes' writes onto the store is a separate,
  approved step.
* It makes **no network calls** and runs **no scanner**: scans are recorded here
  (``record_scan``) by whoever ran the engine; the verdict mapping from the
  engine's ``pass`` / ``fail`` / ``wait`` is :func:`map_engine_verdict` (``pass`` -> ``safe``,
  ``fail`` / ``wait`` -> ``warning``).
* It never stores a secret value: the public views (``public_mcp`` / ``public_skill`` /
  ``public_platform``) drop secret keys from configs and expose environment-variable
  *names* only (``env_keys``), never their values.

Storage, restore, rollback, idempotency
----------------------------------------
* SQLite (stdlib ``sqlite3``), WAL mode + ``busy_timeout``, one transaction per
  operation, a process-wide lock — the same shape as ``poc.kaggle_worker.store``.
* Schema version lives in ``connect_meta`` (``schema_version = 1``); ``ensure_schema``
  is idempotent (``CREATE TABLE IF NOT EXISTS`` + recorded migrations).
* Every upsert is keyed by the item id: upserting the same id twice updates the one
  row, never duplicates it. Replaying the same scan twice with the same
  (``scanned_at``, ``code_hash``) is a no-op.
* Backup / rollback: :meth:`ConnectStore.snapshot` writes an atomic JSON dump
  (0600) of every row to ``<state_dir>/connect/backups/connect-<stamp>.json`` — the
  dump holds the same data as the database (including MCP environment values, so a
  restore is faithful) but never an API key or a sealed blob: keys live only in
  their sealed files under ``<state_dir>/secrets``. :meth:`ConnectStore.restore`
  replaces all rows inside one transaction and auto-snapshots the current state first,
  so a bad restore can itself be undone; :meth:`ConnectStore.rollback` restores the
  newest snapshot. Sealed secret *files* under ``<state_dir>/secrets`` are not part of
  the dump and are not touched by restore/rollback — back them up with the web-key
  backup like every other secret in the repo.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable

from .. import connect as engine
from .workers import read_secret, write_secret

SCHEMA_VERSION = 1
DB_FILENAME = "connect.sqlite3"
BACKUPS_DIRNAME = "backups"
SECRETS_DIRNAME = "secrets"

MCP_KINDS = ("local", "source", "package", "remote")
CONNECTION_STATUSES = ("unknown", "ok", "failed")
PLATFORM_STATUSES = ("not_configured", "configured", "error")
SCAN_VERDICTS = ("safe", "warning")
_ENGINE_TO_STORE_VERDICT = {"pass": "safe", "fail": "warning", "wait": "warning",
                            "safe": "safe", "warning": "warning"}

# Secret-bearing keys: never stored in a public view, never written to a snapshot.
_SECRET_CONFIG_KEYS = ("auth_secret", "token", "secret", "authorization", "api_key")


class ConnectStoreError(ValueError):
    """A Connect store operation cannot proceed (bad input, missing item, bad snapshot)."""


# --------------------------------------------------------------------- hashing

def _utcnow_iso(now: float | None = None) -> str:
    moment = datetime.fromtimestamp(now if now is not None else time.time(), tz=timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def compute_config_hash(config: Any) -> str:
    """SHA-256 of a config dict (canonical JSON): the code hash for a remote MCP, whose
    'code' is its URL + parameters — there is no source tree to hash."""
    text = json.dumps(config, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_dir_hash(path: Path) -> str:
    """SHA-256 over a source tree: sorted relative paths + file bytes. Skips ``.git``,
    ``__pycache__`` and ``.venv`` (generated, not code). A changed file, an added file
    or a removed file all change the hash — that is the point: the scan must be redone."""
    root = Path(path)
    if not root.is_dir():
        raise ConnectStoreError(f"không phải thư mục để băm mã: {path}")
    digest = hashlib.sha256()
    skipped = {".git", "__pycache__", ".venv"}
    files = sorted(p for p in root.rglob("*")
                   if p.is_file() and not any(part in skipped for part in p.relative_to(root).parts))
    for file_path in files:
        digest.update(str(file_path.relative_to(root)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(compute_file_hash(file_path).encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def compute_code_hash(*, kind: str, config: dict) -> str:
    """The code hash to record with a scan, per item kind. Local/source MCP and skills
    hash their source tree; a package hashes its lock integrity when one is stored
    (else its pinned name@version); a remote MCP hashes its config (URL + params)."""
    path = config.get("path")
    if kind in ("local", "source") or kind == "skill":
        if path:
            return compute_dir_hash(Path(path))
        return compute_config_hash(config)
    if kind == "package":
        lock = config.get("lock") or {}
        integrity = lock.get("integrity_sha512") or lock.get("integrity_sha256") or ""
        if integrity:
            return hashlib.sha256(f"lock:{integrity}".encode("utf-8")).hexdigest()
        return compute_config_hash({"package": config.get("package"),
                                    "version": config.get("version"),
                                    "ecosystem": config.get("ecosystem", "npm")})
    return compute_config_hash(config)


def map_engine_verdict(verdict: str) -> str:
    """The engine's ``pass`` / ``fail`` / ``wait`` to the page's ``safe`` / ``warning``.
    ``fail`` and ``wait`` (quarantine included) are both a warning: the item must not
    be treated as safe."""
    try:
        return _ENGINE_TO_STORE_VERDICT[str(verdict).strip().lower()]
    except KeyError as exc:
        raise ConnectStoreError(f"verdict quét không hỗ trợ: {verdict!r} "
                                "(chỉ pass/fail/wait/safe/warning)") from exc


def _registry_scan(scan: dict) -> dict:
    """A store scan row back into the registry's ``last_scan`` shape (the engine's
    vocabulary: the verdict ``pass`` / ``fail`` / ``wait`` lives in
    ``raw_verdict``; the store's ``safe`` / ``warning`` is never written back,
    so the enable gate (``can_enable``) keeps reading what it expects)."""
    out: dict = {"verdict": scan["raw_verdict"],
                 "findings": list((scan.get("details") or {}).get("findings", [])),
                 "scanner": scan["scanner"],
                 "scanner_version": scan["scanner_version"],
                 "scanned_at": scan["scanned_at"]}
    if scan.get("code_hash"):
        out["code_hash"] = scan["code_hash"]
    return out


# --------------------------------------------------------------------- store

_MCP_COLUMNS = ("id", "name", "kind", "config_json", "env_json", "tools_json",
                "connection_status", "last_error", "last_checked_at", "enabled",
                "created_at", "updated_at")
_SKILL_COLUMNS = ("id", "name", "source_path", "description", "version", "enabled",
                  "created_at", "updated_at")
_PLATFORM_COLUMNS = ("id", "name", "api_url", "status", "api_key_ref", "has_api_key",
                     "created_at", "updated_at")
_SCAN_COLUMNS = ("id", "item_kind", "item_id", "verdict", "raw_verdict", "scanner",
                 "scanner_version", "scanned_version", "code_hash", "details_json",
                 "scanned_at", "created_at")


class ConnectStore:
    """SQLite state for the Connect page. Open with the web's ``state_dir``; pass the
    web ``Sealer`` when platform API keys must be written or read."""

    def __init__(self, state_dir: Path, *, sealer=None,
                 clock: Callable[[], float] = time.time) -> None:
        self.state_dir = Path(state_dir)
        self.sealer = sealer
        self.clock = clock
        self.dir = self.state_dir / engine.CONNECT_DIRNAME
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.path = self.dir / DB_FILENAME
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=10.0, check_same_thread=False,
                                     isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 10000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self.ensure_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ schema
    def ensure_schema(self) -> int:
        """Create the tables if missing; idempotent — calling it twice changes nothing."""
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS connect_meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS connect_mcp (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
                    config_json TEXT NOT NULL DEFAULT '{}', env_json TEXT NOT NULL DEFAULT '{}',
                    tools_json TEXT NOT NULL DEFAULT '[]',
                    connection_status TEXT NOT NULL DEFAULT 'unknown',
                    last_error TEXT NOT NULL DEFAULT '',
                    last_checked_at REAL, enabled INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS connect_skills (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, source_path TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '', version TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS connect_platforms (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, api_url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'not_configured',
                    api_key_ref TEXT NOT NULL DEFAULT '', has_api_key INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS connect_scans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_kind TEXT NOT NULL, item_id TEXT NOT NULL,
                    verdict TEXT NOT NULL, raw_verdict TEXT NOT NULL,
                    scanner TEXT NOT NULL DEFAULT '', scanner_version TEXT NOT NULL DEFAULT '',
                    scanned_version TEXT NOT NULL DEFAULT '', code_hash TEXT NOT NULL DEFAULT '',
                    details_json TEXT NOT NULL DEFAULT '{}',
                    scanned_at TEXT NOT NULL, created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_connect_scans_item
                    ON connect_scans (item_kind, item_id, scanned_at DESC, id DESC);
                """)
            row = self._conn.execute(
                "SELECT value FROM connect_meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO connect_meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),))
            return SCHEMA_VERSION

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _clean_config(config: dict | None) -> dict:
        if config is None:
            return {}
        if not isinstance(config, dict):
            raise ConnectStoreError("config phải là dict")
        return {str(k): v for k, v in config.items()}

    @staticmethod
    def _public_config(config: dict) -> dict:
        return {k: v for k, v in config.items() if k not in _SECRET_CONFIG_KEYS}

    def _latest_scan_row(self, item_kind: str, item_id: str):
        return self._conn.execute(
            "SELECT * FROM connect_scans WHERE item_kind = ? AND item_id = ? "
            "ORDER BY scanned_at DESC, id DESC LIMIT 1", (item_kind, item_id)).fetchone()

    @staticmethod
    def _derived_status(enabled: bool, last_scan) -> str:
        """The page status, same derivation as ``connect.tool_status``: enabled /
        pending_scan / pending_approval / disabled — from stored fields only."""
        if enabled:
            return "enabled"
        if last_scan is None:
            return "pending_scan"
        if last_scan["verdict"] == "safe":
            return "pending_approval"
        return "disabled"

    # ------------------------------------------------------------------ MCP
    def upsert_mcp(self, name: str, kind: str, config: dict | None = None, *,
                   item_id: str | None = None, env: dict | None = None,
                   tools: list | None = None, connection_status: str = "unknown",
                   enabled: bool = False) -> dict:
        """Insert or update one MCP by id. Idempotent: the same id never creates a
        second row, and replaying the same payload leaves the same single row."""
        name = (name or "").strip()
        if not name:
            raise ConnectStoreError("cần tên cho MCP")
        if kind not in MCP_KINDS:
            raise ConnectStoreError(f"kind MCP không hỗ trợ: {kind!r} (chỉ {', '.join(MCP_KINDS)})")
        if connection_status not in CONNECTION_STATUSES:
            raise ConnectStoreError(f"trạng thái kết nối không hỗ trợ: {connection_status!r}")
        config = self._clean_config(config)
        if kind in ("local", "source"):
            command = config.get("command")
            if not command or not all(isinstance(p, str) and p for p in command):
                raise ConnectStoreError("MCP local/source cần config.command là danh sách lệnh")
        elif kind == "remote":
            url = config.get("url", "")
            if not isinstance(url, str) or not url.startswith("https://"):
                raise ConnectStoreError("remote MCP phải dùng https://")
        elif kind == "package":
            try:
                engine.validate_package_spec(config.get("ecosystem", "npm"),
                                             config.get("package", ""), config.get("version", ""),
                                             config.get("registry") or (
                                                 engine.OFFICIAL_NPM_REGISTRY
                                                 if config.get("ecosystem", "npm") == "npm"
                                                 else engine.OFFICIAL_PYPI_REGISTRY))
            except engine.ConnectError as exc:
                raise ConnectStoreError(str(exc)) from exc
        env = dict(env or {})
        tools = [str(t) for t in (tools or [])]
        item_id = item_id or engine.new_tool_id()
        now = self.clock()
        with self._lock:
            row = self._conn.execute("SELECT created_at FROM connect_mcp WHERE id = ?",
                                     (item_id,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO connect_mcp (" + ",".join(_MCP_COLUMNS) + ") "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (item_id, name, kind, json.dumps(config, ensure_ascii=False),
                     json.dumps(env, ensure_ascii=False), json.dumps(tools, ensure_ascii=False),
                     connection_status, "", None, 1 if enabled else 0, now, now))
            else:
                self._conn.execute(
                    "UPDATE connect_mcp SET name=?, kind=?, config_json=?, env_json=?, "
                    "tools_json=?, connection_status=?, enabled=?, updated_at=? WHERE id=?",
                    (name, kind, json.dumps(config, ensure_ascii=False),
                     json.dumps(env, ensure_ascii=False), json.dumps(tools, ensure_ascii=False),
                     connection_status, 1 if enabled else 0, now, item_id))
        return self.get_mcp(item_id)  # type: ignore[return-value]

    def get_mcp(self, item_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM connect_mcp WHERE id = ?",
                                     (item_id,)).fetchone()
        return None if row is None else self._mcp_row(row)

    def list_mcp(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM connect_mcp ORDER BY name").fetchall()
        return [self._mcp_row(r) for r in rows]

    def _mcp_row(self, row) -> dict:
        config = json.loads(row["config_json"])
        last_scan = self._latest_scan_row("mcp", row["id"])
        return {"id": row["id"], "name": row["name"], "kind": row["kind"],
                "config": config,
                "env": json.loads(row["env_json"]),
                "tools": json.loads(row["tools_json"]),
                "connection_status": row["connection_status"],
                "last_error": row["last_error"],
                "last_checked_at": row["last_checked_at"],
                "enabled": bool(row["enabled"]),
                "status": self._derived_status(bool(row["enabled"]), last_scan),
                "last_scan": None if last_scan is None else self._scan_row(last_scan),
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def public_mcp(self, row: dict) -> dict:
        """What the browser may see: no secret values in ``config``, environment
        variable *names* only (``env_keys``) — a value may itself be a token."""
        out = dict(row)
        out["config"] = self._public_config(dict(row.get("config", {})))
        out["env_keys"] = sorted(str(k) for k in (row.get("env") or {}))
        out.pop("env", None)
        return out

    def set_mcp_enabled(self, item_id: str, enabled: bool) -> dict:
        return self._set_flag("connect_mcp", item_id, enabled, self.get_mcp)

    def set_mcp_connection(self, item_id: str, status: str, *,
                           tools: list | None = None, error: str = "") -> dict:
        if status not in CONNECTION_STATUSES:
            raise ConnectStoreError(f"trạng thái kết nối không hỗ trợ: {status!r}")
        with self._lock:
            if self._conn.execute("SELECT 1 FROM connect_mcp WHERE id = ?",
                                  (item_id,)).fetchone() is None:
                raise ConnectStoreError(f"không có MCP {item_id!r}")
            self._conn.execute(
                "UPDATE connect_mcp SET connection_status=?, last_error=?, "
                "last_checked_at=?, updated_at=? WHERE id=?",
                (status, error[:500], self.clock(), self.clock(), item_id))
            if tools is not None:
                self._conn.execute("UPDATE connect_mcp SET tools_json=? WHERE id=?",
                                   (json.dumps([str(t) for t in tools], ensure_ascii=False),
                                    item_id))
        return self.get_mcp(item_id)  # type: ignore[return-value]

    def delete_mcp(self, item_id: str) -> bool:
        """Delete the MCP, its scan history, and its sealed auth file if one exists.
        Returns False when the id was unknown (nothing to delete)."""
        with self._lock:
            gone = self._conn.execute("DELETE FROM connect_mcp WHERE id = ?",
                                      (item_id,)).rowcount > 0
            self._conn.execute("DELETE FROM connect_scans WHERE item_kind='mcp' AND item_id=?",
                               (item_id,))
        if gone:
            try:
                engine.secret_path(self.state_dir, item_id).unlink()
            except OSError:
                pass
        return gone

    # ------------------------------------------------------------------ skills
    def upsert_skill(self, name: str, source_path: str, *, item_id: str | None = None,
                     description: str = "", version: str = "", enabled: bool = False) -> dict:
        name, source_path = (name or "").strip(), (source_path or "").strip()
        if not name:
            raise ConnectStoreError("cần tên cho skill")
        if not source_path:
            raise ConnectStoreError("skill cần file nguồn (source_path)")
        item_id = item_id or engine.new_tool_id()
        now = self.clock()
        with self._lock:
            exists = self._conn.execute("SELECT 1 FROM connect_skills WHERE id = ?",
                                        (item_id,)).fetchone() is not None
            if not exists:
                self._conn.execute(
                    "INSERT INTO connect_skills (" + ",".join(_SKILL_COLUMNS) + ") "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (item_id, name, source_path, description, version,
                     1 if enabled else 0, now, now))
            else:
                self._conn.execute(
                    "UPDATE connect_skills SET name=?, source_path=?, description=?, "
                    "version=?, enabled=?, updated_at=? WHERE id=?",
                    (name, source_path, description, version, 1 if enabled else 0, now, item_id))
        return self.get_skill(item_id)  # type: ignore[return-value]

    def get_skill(self, item_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM connect_skills WHERE id = ?",
                                     (item_id,)).fetchone()
        return None if row is None else self._skill_row(row)

    def list_skills(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM connect_skills ORDER BY name").fetchall()
        return [self._skill_row(r) for r in rows]

    def _skill_row(self, row) -> dict:
        last_scan = self._latest_scan_row("skill", row["id"])
        return {"id": row["id"], "name": row["name"], "source_path": row["source_path"],
                "description": row["description"], "version": row["version"],
                "enabled": bool(row["enabled"]),
                "status": self._derived_status(bool(row["enabled"]), last_scan),
                "last_scan": None if last_scan is None else self._scan_row(last_scan),
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def public_skill(self, row: dict) -> dict:
        return dict(row)

    def set_skill_enabled(self, item_id: str, enabled: bool) -> dict:
        return self._set_flag("connect_skills", item_id, enabled, self.get_skill)

    def delete_skill(self, item_id: str) -> bool:
        with self._lock:
            gone = self._conn.execute("DELETE FROM connect_skills WHERE id = ?",
                                      (item_id,)).rowcount > 0
            self._conn.execute("DELETE FROM connect_scans WHERE item_kind='skill' AND item_id=?",
                               (item_id,))
        return gone

    def _set_flag(self, table: str, item_id: str, enabled: bool, getter) -> dict:
        with self._lock:
            changed = self._conn.execute(
                f"UPDATE {table} SET enabled=?, updated_at=? WHERE id=?",
                (1 if enabled else 0, self.clock(), item_id)).rowcount
        if not changed:
            raise ConnectStoreError(f"không có mục {item_id!r} trong {table}")
        return getter(item_id)

    # ------------------------------------------------------------------ platforms (công cụ)
    def upsert_platform(self, platform_id: str, name: str, api_url: str = "", *,
                        status: str = "not_configured") -> dict:
        platform_id, name = (platform_id or "").strip(), (name or "").strip()
        if not platform_id or not name:
            raise ConnectStoreError("platform cần id và tên")
        if status not in PLATFORM_STATUSES:
            raise ConnectStoreError(f"trạng thái platform không hỗ trợ: {status!r}")
        now = self.clock()
        with self._lock:
            row = self._conn.execute("SELECT api_key_ref, has_api_key FROM connect_platforms "
                                     "WHERE id = ?", (platform_id,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO connect_platforms (" + ",".join(_PLATFORM_COLUMNS) + ") "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (platform_id, name, api_url, status, "", 0, now, now))
            else:
                self._conn.execute(
                    "UPDATE connect_platforms SET name=?, api_url=?, status=?, updated_at=? "
                    "WHERE id=?", (name, api_url, status, now, platform_id))
        return self.get_platform(platform_id)  # type: ignore[return-value]

    def get_platform(self, platform_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM connect_platforms WHERE id = ?",
                                     (platform_id,)).fetchone()
        return None if row is None else self._platform_row(row)

    def list_platforms(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM connect_platforms ORDER BY name").fetchall()
        return [self._platform_row(r) for r in rows]

    def _platform_row(self, row) -> dict:
        return {"id": row["id"], "name": row["name"], "api_url": row["api_url"],
                "status": row["status"], "api_key_ref": row["api_key_ref"],
                "has_api_key": bool(row["has_api_key"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def public_platform(self, row: dict) -> dict:
        """What the browser may see: whether a key is stored — never the key, never
        even the sealed blob (the blob lives in its own file, not in this row)."""
        return {k: v for k, v in row.items() if k != "api_key_ref"}

    def platform_secret_path(self, platform_id: str) -> Path:
        return self.state_dir / SECRETS_DIRNAME / f"connect_platform_{platform_id}"

    def set_platform_api_key(self, platform_id: str, api_key: str) -> dict:
        """Seal the platform API key into its own 0600 file (Sealer, AES-256-GCM) and
        store only the reference + flag. No sealer -> fail closed: a key must never
        fall back to plaintext. The key value never enters the database or a snapshot."""
        if self.sealer is None:
            raise ConnectStoreError(
                "cần khóa web (sealer) để lưu API key — không lưu plaintext")
        if not api_key or not str(api_key).strip():
            raise ConnectStoreError("API key trống")
        with self._lock:
            if self._conn.execute("SELECT 1 FROM connect_platforms WHERE id = ?",
                                  (platform_id,)).fetchone() is None:
                raise ConnectStoreError(f"không có platform {platform_id!r}")
        path = self.platform_secret_path(platform_id)
        write_secret(path, str(api_key), sealer=self.sealer)
        with self._lock:
            self._conn.execute(
                "UPDATE connect_platforms SET api_key_ref=?, has_api_key=1, updated_at=? "
                "WHERE id=?", (str(path), self.clock(), platform_id))
        return self.get_platform(platform_id)  # type: ignore[return-value]

    def get_platform_api_key(self, platform_id: str) -> str:
        """The stored key, unsealed — caller only, never for the browser. Needs the
        sealer that sealed it; a missing key file raises ConnectStoreError."""
        if self.sealer is None:
            raise ConnectStoreError("cần khóa web (sealer) để đọc API key đã niêm phong")
        row = self.get_platform(platform_id)
        if row is None or not row["has_api_key"]:
            raise ConnectStoreError(f"platform {platform_id!r} chưa lưu API key")
        path = self.platform_secret_path(platform_id)
        if not path.exists():
            raise ConnectStoreError(f"file API key của {platform_id!r} đã mất: {path}")
        return read_secret(path, sealer=self.sealer)

    def clear_platform_api_key(self, platform_id: str) -> dict:
        with self._lock:
            changed = self._conn.execute(
                "UPDATE connect_platforms SET api_key_ref='', has_api_key=0, updated_at=? "
                "WHERE id=?", (self.clock(), platform_id)).rowcount
        if not changed:
            raise ConnectStoreError(f"không có platform {platform_id!r}")
        try:
            self.platform_secret_path(platform_id).unlink()
        except OSError:
            pass
        return self.get_platform(platform_id)  # type: ignore[return-value]

    def delete_platform(self, platform_id: str) -> bool:
        """Delete the platform, its scan history, and its sealed API key file if
        one exists. Returns False when the id was unknown (nothing to delete)."""
        with self._lock:
            gone = self._conn.execute("DELETE FROM connect_platforms WHERE id = ?",
                                      (platform_id,)).rowcount > 0
            self._conn.execute("DELETE FROM connect_scans WHERE item_kind='platform' "
                               "AND item_id=?", (platform_id,))
        if gone:
            try:
                self.platform_secret_path(platform_id).unlink()
            except OSError:
                pass
        return gone

    def set_platform_status(self, platform_id: str, status: str) -> dict:
        if status not in PLATFORM_STATUSES:
            raise ConnectStoreError(f"trạng thái platform không hỗ trợ: {status!r}")
        with self._lock:
            changed = self._conn.execute(
                "UPDATE connect_platforms SET status=?, updated_at=? WHERE id=?",
                (status, self.clock(), platform_id)).rowcount
        if not changed:
            raise ConnectStoreError(f"không có platform {platform_id!r}")
        return self.get_platform(platform_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------ scans
    def record_scan(self, item_kind: str, item_id: str, *, verdict: str, scanner: str = "",
                    scanner_version: str = "", scanned_version: str = "",
                    code_hash: str = "", details: dict | None = None,
                    scanned_at: str | None = None) -> dict:
        """Append one scan result for one item. Idempotent: replaying a scan with the
        same (item, scanned_at, code_hash, verdict) returns the existing row instead
        of a duplicate. ``verdict`` accepts the engine's pass/fail/wait or the
        page's safe/warning; the stored ``verdict`` is always safe/warning and
        ``raw_verdict`` keeps what was passed in."""
        if item_kind not in ("mcp", "skill", "platform"):
            raise ConnectStoreError(f"loại mục quét không hỗ trợ: {item_kind!r}")
        table = {"mcp": "connect_mcp", "skill": "connect_skills",
                 "platform": "connect_platforms"}[item_kind]
        with self._lock:
            if self._conn.execute(f"SELECT 1 FROM {table} WHERE id = ?",
                                  (item_id,)).fetchone() is None:
                raise ConnectStoreError(f"không có {item_kind} {item_id!r} để ghi kết quả quét")
            stored = map_engine_verdict(verdict)
            stamp = scanned_at or _utcnow_iso(self.clock())
            details_text = json.dumps(details or {}, ensure_ascii=False, sort_keys=True)
            dup = self._conn.execute(
                "SELECT * FROM connect_scans WHERE item_kind=? AND item_id=? AND scanned_at=? "
                "AND code_hash=? AND verdict=?", (item_kind, item_id, stamp, code_hash,
                                                  stored)).fetchone()
            if dup is not None:
                return self._scan_row(dup)
            cursor = self._conn.execute(
                "INSERT INTO connect_scans (" + ",".join(_SCAN_COLUMNS[1:]) + ") "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (item_kind, item_id, stored, str(verdict), scanner, scanner_version,
                 scanned_version, code_hash, details_text, stamp, self.clock()))
            row = self._conn.execute("SELECT * FROM connect_scans WHERE id = ?",
                                     (cursor.lastrowid,)).fetchone()
        return self._scan_row(row)

    def latest_scan(self, item_kind: str, item_id: str) -> dict | None:
        with self._lock:
            row = self._latest_scan_row(item_kind, item_id)
        return None if row is None else self._scan_row(row)

    def scan_history(self, item_kind: str, item_id: str, *, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM connect_scans WHERE item_kind=? AND item_id=? "
                "ORDER BY scanned_at DESC, id DESC LIMIT ?",
                (item_kind, item_id, max(1, limit))).fetchall()
        return [self._scan_row(r) for r in rows]

    def clear_scans(self, item_kind: str, item_id: str) -> int:
        """Drop every recorded scan for one item (the code changed, so the old
        scans no longer cover it). Returns how many rows were dropped. The
        scan report *files* under ``scans/`` are the audit trail and are left
        alone — only the store's latest-scan view is invalidated."""
        if item_kind not in ("mcp", "skill", "platform"):
            raise ConnectStoreError(f"loại mục quét không hỗ trợ: {item_kind!r}")
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM connect_scans WHERE item_kind=? AND item_id=?",
                (item_kind, item_id))
            return cursor.rowcount

    def _scan_row(self, row) -> dict:
        return {"id": row["id"], "item_kind": row["item_kind"], "item_id": row["item_id"],
                "verdict": row["verdict"], "raw_verdict": row["raw_verdict"],
                "scanner": row["scanner"], "scanner_version": row["scanner_version"],
                "scanned_version": row["scanned_version"], "code_hash": row["code_hash"],
                "details": json.loads(row["details_json"]),
                "scanned_at": row["scanned_at"], "created_at": row["created_at"]}

    def scan_is_stale(self, item_kind: str, item_id: str, current_code_hash: str) -> bool | None:
        """Has the code changed since the last scan? True = changed (scan again),
        False = same code, None = never scanned. Compared in constant time."""
        latest = self.latest_scan(item_kind, item_id)
        if latest is None:
            return None
        stored = latest.get("code_hash") or ""
        if not stored or not current_code_hash:
            return True
        import hmac
        return not hmac.compare_digest(stored, current_code_hash)

    # ------------------------------------------------------------------ registry adoption
    def sync_from_registry(self) -> dict:
        """Adopt the live registry (``tools.json``) into this store: every MCP and
        skill becomes (or stays) one row; platforms keep their stored status. One-way
        and idempotent — running it twice changes nothing the second time, and it
        never deletes rows the registry no longer names (deletes stay explicit)."""
        registry = engine.load_registry(self.state_dir)
        counts = {"mcp": 0, "skills": 0, "platforms": 0}
        for tool in registry.get("mcp", []):
            tool_id = str(tool.get("id") or engine.new_tool_id())
            # A secret that leaked into a registry config (legacy) must not
            # move into the database: secrets live only in sealed files.
            config = {k: v for k, v in (tool.get("config") or {}).items()
                      if k not in _SECRET_CONFIG_KEYS}
            env = {k: v for k, v in (tool.get("env") or {}).items()} if isinstance(
                tool.get("env"), dict) else {}
            self.upsert_mcp(str(tool.get("name", tool_id)), str(tool.get("kind", "local")),
                            config, item_id=tool_id, env=env,
                            tools=list(tool.get("tools") or []),
                            enabled=bool(tool.get("enabled")))
            last = tool.get("last_scan")
            if isinstance(last, dict) and last.get("verdict") and last.get("scanned_at"):
                self.record_scan("mcp", tool_id, verdict=str(last.get("verdict")),
                                 scanner=str(last.get("scanner", "")),
                                 scanner_version=str(last.get("scanner_version", "")),
                                 scanned_version=str(
                                     config.get("version", "") or tool.get("version", "")),
                                 code_hash=str(last.get("code_hash", "")),
                                 details={"findings": last.get("findings", [])},
                                 scanned_at=str(last.get("scanned_at")))
            counts["mcp"] += 1
        for tool in registry.get("skills", []):
            tool_id = str(tool.get("id") or engine.new_tool_id())
            config = dict(tool.get("config") or {})
            self.upsert_skill(str(tool.get("name", tool_id)),
                              str(config.get("path", "") or tool.get("path", "")),
                              item_id=tool_id,
                              description=str(config.get("description", "")
                                              or tool.get("description", "")),
                              version=str(config.get("version", "") or tool.get("version", "")),
                              enabled=bool(tool.get("enabled")))
            last = tool.get("last_scan")
            if isinstance(last, dict) and last.get("verdict") and last.get("scanned_at"):
                self.record_scan("skill", tool_id, verdict=str(last.get("verdict")),
                                 scanner=str(last.get("scanner", "")),
                                 scanner_version=str(last.get("scanner_version", "")),
                                 scanned_version=str(config.get("version", "")
                                                     or tool.get("version", "")),
                                 code_hash=str(last.get("code_hash", "")),
                                 details={"findings": last.get("findings", [])},
                                 scanned_at=str(last.get("scanned_at")))
            counts["skills"] += 1
        for entry in registry.get("platforms", []):
            platform_id = str(entry.get("id", ""))
            if not platform_id:
                continue
            self.upsert_platform(platform_id, str(entry.get("name", platform_id)),
                                 str(entry.get("api_url", "") or entry.get("url", "")),
                                 status=str(entry.get("status", "not_configured"))
                                 if str(entry.get("status", "")) in PLATFORM_STATUSES
                                 else "not_configured")
            counts["platforms"] += 1
        return counts

    # ------------------------------------------------------------------ registry mirror
    # The store is the source the new router writes; ``tools.json`` stays as a
    # read-compat mirror for the old routes, the inventory and the chat merge.
    # Only the methods in this section write ``tools.json`` — no router writes
    # it directly. The mirror never drops data the store cannot see (package
    # ``lock``, ``scan_fingerprint``, ``has_auth``, platform ``enabled`` /
    # ``last_check`` are preserved from the registry entry), and registry order
    # is preserved: store-only rows are appended at the end.
    def merged_registry(self, *, catalogue_ids=()) -> dict:
        """The registry with this store's rows overlaid. Read-only: nothing is
        written. A store row with no scan clears the registry entry's
        ``last_scan`` (and its ``scan_fingerprint``) — that is how a PUT that
        changed the code invalidates the old scan. ``catalogue_ids`` are the
        platform ids whose ``status`` is computed by the old router
        (``_platform_status``) instead of stored: the mirror never writes a
        status for them, so a stored ``not_configured`` can never shadow a
        configured catalogue platform."""
        catalogue = {str(i) for i in catalogue_ids}
        registry = engine.load_registry(self.state_dir)
        merged = {"mcp": self._merged_tools(
            registry.get("mcp", []), "mcp"),
            "skills": self._merged_tools(registry.get("skills", []), "skill"),
            "platforms": self._merged_platforms(registry.get("platforms", []),
                                                catalogue)}
        return merged

    def _merged_tools(self, entries: list, kind: str) -> list[dict]:
        rows = ({row["id"]: row for row in self.list_mcp()} if kind == "mcp"
                else {row["id"]: row for row in self.list_skills()})
        out: list[dict] = []
        for entry in entries:
            row = rows.pop(str(entry.get("id", "")), None)
            if row is None:
                out.append(dict(entry))
                continue
            merged = dict(entry)
            if kind == "mcp":
                merged.update({"id": row["id"], "name": row["name"], "kind": row["kind"],
                               "config": {k: v for k, v in row["config"].items()
                                          if k not in _SECRET_CONFIG_KEYS},
                               "env": dict(row["env"]), "tools": list(row["tools"]),
                               "enabled": bool(row["enabled"])})
            else:
                config = dict(entry.get("config", {}) or {})
                config["path"] = row["source_path"]
                if row["description"]:
                    config["description"] = row["description"]
                if row["version"]:
                    config["version"] = row["version"]
                merged.update({"id": row["id"], "name": row["name"],
                               "config": config, "enabled": bool(row["enabled"])})
            scan = self.latest_scan(kind, row["id"])
            if scan is None:
                merged["last_scan"] = None
                merged.pop("scan_fingerprint", None)
            else:
                merged["last_scan"] = _registry_scan(scan)
            out.append(merged)
        for row in rows.values():
            if kind == "mcp":
                merged = {"id": row["id"], "kind": row["kind"], "name": row["name"],
                          "enabled": bool(row["enabled"]),
                          "config": {k: v for k, v in row["config"].items()
                                     if k not in _SECRET_CONFIG_KEYS},
                          "env": dict(row["env"]), "tools": list(row["tools"]),
                          "lock": None, "last_scan": None}
            else:
                config: dict = {"path": row["source_path"],
                                "scanner": engine.DEFAULT_SKILL_SCANNER}
                if row["description"]:
                    config["description"] = row["description"]
                if row["version"]:
                    config["version"] = row["version"]
                merged = {"id": row["id"], "kind": "skill", "name": row["name"],
                          "enabled": bool(row["enabled"]), "config": config,
                          "lock": None, "last_scan": None}
            scan = self.latest_scan(kind, row["id"])
            if scan is not None:
                merged["last_scan"] = _registry_scan(scan)
            out.append(merged)
        return out

    def _merged_platforms(self, entries: list, catalogue: set) -> list[dict]:
        rows = {row["id"]: row for row in self.list_platforms()}
        out: list[dict] = []
        for entry in entries:
            row = rows.pop(str(entry.get("id", "")), None)
            if row is None:
                # Platform tự thêm đã xóa khỏi store thì cũng rời khỏi gương
                # (route DELETE xóa store trước rồi mới ghi gương); catalogue
                # không bao giờ bị bỏ — trạng thái của nó do router cũ tính.
                if str(entry.get("id", "")) not in catalogue:
                    continue
                out.append(dict(entry))
                continue
            merged = dict(entry)
            merged["name"] = row["name"]
            if row["api_url"]:
                merged.setdefault("config", {})["api_url"] = row["api_url"]
            if row["id"] not in catalogue:
                merged["status"] = row["status"]
            out.append(merged)
        for row in rows.values():
            merged = {"id": row["id"], "kind": "platform", "name": row["name"],
                      "enabled": False, "config": {}, "last_check": None}
            if row["api_url"]:
                merged["config"] = {"api_url": row["api_url"]}
            if row["id"] not in catalogue:
                merged["status"] = row["status"]
            out.append(merged)
        return out

    def sync_to_registry(self, *, catalogue_ids=(), overrides: dict | None = None) -> dict:
        """Write the merged registry (see :meth:`merged_registry`) to
        ``tools.json`` and return it. ``overrides`` sets registry-only fields
        the store does not model — ``{collection: {id: {field: value}}}``,
        e.g. a remote MCP's ``has_auth`` after resealing, or a platform's
        ``last_check`` after a connection test. This is the only write path
        from the store to ``tools.json`` besides :meth:`set_platform_runtime`."""
        merged = self.merged_registry(catalogue_ids=catalogue_ids)
        for collection, items in (overrides or {}).items():
            for tool_id, fields in (items or {}).items():
                entry = next((t for t in merged.get(collection, [])
                              if t.get("id") == tool_id), None)
                if entry is None:
                    continue
                for key, value in (fields or {}).items():
                    entry[key] = value
        engine.save_registry(self.state_dir, merged)
        return merged

    def set_platform_runtime(self, platform_id: str, *, enabled: bool | None = None,
                             last_check: dict | None = None,
                             template: dict | None = None) -> dict:
        """Set a platform's registry-only runtime fields (``enabled`` /
        ``last_check``) — the v1 schema does not model them, so they live in
        the registry entry, written here by the store, never by a router. A
        missing entry is created from ``template`` (a catalogue entry); without
        a template an unknown id raises instead of inventing a platform."""
        registry = engine.load_registry(self.state_dir)
        entry = next((p for p in registry.get("platforms", [])
                      if p.get("id") == platform_id), None)
        if entry is None:
            if template is None:
                raise ConnectStoreError(f"không có platform {platform_id!r}")
            entry = {"id": platform_id, "kind": "platform",
                     "name": str(template.get("name", platform_id)),
                     "enabled": False, "config": {}, "last_check": None}
            registry["platforms"].append(entry)
        if enabled is not None:
            entry["enabled"] = bool(enabled)
        if last_check is not None:
            entry["last_check"] = last_check
        engine.save_registry(self.state_dir, registry)
        return dict(entry)

    # ------------------------------------------------------------------ export / snapshot / rollback
    def export_state(self) -> dict:
        """Every row in public form (no secret values, env names only) — the shape a
        backup, a debug dump or a future migration reads."""
        return {"schema_version": SCHEMA_VERSION,
                "mcp": [self.public_mcp(m) for m in self.list_mcp()],
                "skills": [self.public_skill(s) for s in self.list_skills()],
                "platforms": [self.public_platform(p) for p in self.list_platforms()],
                "scans": [self._scan_row(r) for r in self._conn.execute(
                    "SELECT * FROM connect_scans ORDER BY scanned_at, id").fetchall()]}

    def _atomic_write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        temp = path.with_name(path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temp, path)

    def _full_dump(self) -> dict:
        """Every row with full values (including MCP env values) — the snapshot shape.
        API keys are still absent: the database never holds one, only ``api_key_ref``
        + ``has_api_key``."""
        with self._lock:
            return {"schema_version": SCHEMA_VERSION,
                    "mcp": [self._mcp_row(r) for r in self._conn.execute(
                        "SELECT * FROM connect_mcp ORDER BY id").fetchall()],
                    "skills": [self._skill_row(r) for r in self._conn.execute(
                        "SELECT * FROM connect_skills ORDER BY id").fetchall()],
                    "platforms": [self._platform_row(r) for r in self._conn.execute(
                        "SELECT * FROM connect_platforms ORDER BY id").fetchall()],
                    "scans": [self._scan_row(r) for r in self._conn.execute(
                        "SELECT * FROM connect_scans ORDER BY scanned_at, id").fetchall()]}

    def snapshot(self, *, label: str = "") -> Path:
        """Write a timestamped backup of the whole store (full rows — see
        :meth:`_full_dump`; no API key or sealed blob is ever in it) and return its
        path. The newest snapshot is what ``rollback`` uses."""
        stamp = _utcnow_iso(self.clock()).replace(":", "").replace("-", "").replace("T", "-")
        backups = self.dir / BACKUPS_DIRNAME
        backups.mkdir(parents=True, exist_ok=True)
        name = f"connect-{stamp}.json"
        path = backups / name
        counter = 1
        while path.exists():
            counter += 1
            path = backups / f"connect-{stamp}-{counter}.json"
        data = self._full_dump()
        if label:
            data["label"] = label
        self._atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return path

    def list_snapshots(self) -> list[Path]:
        backups = self.dir / BACKUPS_DIRNAME
        if not backups.is_dir():
            return []
        return sorted(p for p in backups.iterdir()
                      if p.is_file() and p.name.startswith("connect-") and p.suffix == ".json")

    def restore(self, path: Path) -> dict:
        """Replace all rows with a snapshot's contents, inside one transaction.
        Auto-snapshots the current state first (returned as ``pre_restore_snapshot``),
        so a bad restore can be undone with ``rollback``. Restoring the same snapshot
        twice leaves identical rows. Secret files are untouched (see module docstring)."""
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConnectStoreError(f"không đọc được snapshot {path}: {exc}") from exc
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            raise ConnectStoreError(
                f"snapshot {path} không đúng dạng (schema_version phải là {SCHEMA_VERSION})")
        for key in ("mcp", "skills", "platforms", "scans"):
            if not isinstance(data.get(key), list):
                raise ConnectStoreError(f"snapshot {path}: mục {key!r} không phải danh sách")
        pre = self.snapshot(label="pre-restore")
        with self._lock:
            with self._conn:  # one transaction: all rows or none
                self._conn.execute("DELETE FROM connect_scans")
                self._conn.execute("DELETE FROM connect_mcp")
                self._conn.execute("DELETE FROM connect_skills")
                self._conn.execute("DELETE FROM connect_platforms")
                for item in data["mcp"]:
                    env = {}
                    if isinstance(item.get("env"), dict):
                        env = item["env"]
                    self._conn.execute(
                        "INSERT INTO connect_mcp (" + ",".join(_MCP_COLUMNS) + ") "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (item["id"], item["name"], item["kind"],
                         json.dumps(item.get("config", {}), ensure_ascii=False),
                         json.dumps(env, ensure_ascii=False),
                         json.dumps(item.get("tools", []), ensure_ascii=False),
                         item.get("connection_status", "unknown"),
                         item.get("last_error", ""), item.get("last_checked_at"),
                         1 if item.get("enabled") else 0,
                         item.get("created_at", self.clock()),
                         item.get("updated_at", self.clock())))
                for item in data["skills"]:
                    self._conn.execute(
                        "INSERT INTO connect_skills (" + ",".join(_SKILL_COLUMNS) + ") "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (item["id"], item["name"], item["source_path"],
                         item.get("description", ""), item.get("version", ""),
                         1 if item.get("enabled") else 0,
                         item.get("created_at", self.clock()),
                         item.get("updated_at", self.clock())))
                for item in data["platforms"]:
                    self._conn.execute(
                        "INSERT INTO connect_platforms (" + ",".join(_PLATFORM_COLUMNS) + ") "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (item["id"], item["name"], item.get("api_url", ""),
                         item.get("status", "not_configured"),
                         item.get("api_key_ref", ""),
                         1 if item.get("has_api_key") else 0,
                         item.get("created_at", self.clock()),
                         item.get("updated_at", self.clock())))
                for scan in data["scans"]:
                    self._conn.execute(
                        "INSERT INTO connect_scans (" + ",".join(_SCAN_COLUMNS) + ") "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (scan.get("id"), scan["item_kind"], scan["item_id"],
                         scan["verdict"], scan.get("raw_verdict", scan["verdict"]),
                         scan.get("scanner", ""), scan.get("scanner_version", ""),
                         scan.get("scanned_version", ""), scan.get("code_hash", ""),
                         json.dumps(scan.get("details", {}), ensure_ascii=False,
                                    sort_keys=True),
                         scan["scanned_at"], scan.get("created_at", self.clock())))
        return {"restored_from": str(path), "pre_restore_snapshot": str(pre),
                "mcp": len(data["mcp"]), "skills": len(data["skills"]),
                "platforms": len(data["platforms"]), "scans": len(data["scans"])}

    def rollback(self) -> dict:
        """Restore the newest snapshot. Raises when there is no snapshot to roll back to."""
        snapshots = self.list_snapshots()
        if not snapshots:
            raise ConnectStoreError("không có snapshot nào để rollback")
        return self.restore(snapshots[-1])
