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
import json
import os
from pathlib import Path
import sqlite3
import tempfile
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
    'code' is its URL + parameters — there is no source tree to hash. Delegates to
    the engine so the store and the enable gate hash identically."""
    return engine.compute_config_hash(config)


def compute_file_hash(path: Path) -> str:
    return engine.compute_file_hash(Path(path))


def compute_dir_hash(path: Path) -> str:
    """SHA-256 over a source tree (engine.compute_dir_hash): sorted relative
    paths + file bytes, skipping ``.git``/``__pycache__``/``.venv``. A changed
    file, an added file or a removed file all change the hash — that is the
    point: the scan must be redone."""
    try:
        return engine.compute_dir_hash(Path(path))
    except engine.ConnectError as exc:
        raise ConnectStoreError(str(exc)) from exc


def compute_code_hash(*, kind: str, config: dict) -> str:
    """The code hash to record with a scan, per item kind (engine.compute_code_hash):
    local/source MCP and skills hash their source tree; a package hashes its lock
    integrity when one is stored (else its pinned name@version); a remote MCP
    hashes its config (URL + params)."""
    return engine.compute_code_hash(kind, config)


def map_engine_verdict(verdict: str) -> str:
    """The engine's ``pass`` / ``fail`` / ``wait`` to the page's ``safe`` / ``warning``.
    ``fail`` and ``wait`` (quarantine included) are both a warning: the item must not
    be treated as safe."""
    try:
        return _ENGINE_TO_STORE_VERDICT[str(verdict).strip().lower()]
    except KeyError as exc:
        raise ConnectStoreError(f"verdict quét không hỗ trợ: {verdict!r} "
                                "(chỉ pass/fail/wait/safe/warning)") from exc


def _scan_stamp(scan: dict) -> tuple[str, str, str]:
    """Identity of one scan result: (scanned_at, code_hash, verdict).
    Two scans sharing a timestamp still differ when the code or the
    verdict differs; replaying the same scan yields the same stamp."""
    return (str(scan.get("scanned_at", "")), str(scan.get("code_hash", "") or ""),
            str(scan.get("raw_verdict") or scan.get("verdict", "")))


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
        if self.dir.is_symlink():
            raise ConnectStoreError(f"{self.dir} là symlink; thư mục connect phải là thư mục thật")
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.path = self.dir / DB_FILENAME
        # Registry scan stamps this instance has already seen (set by
        # sync_from_registry / scan adoption): how sync_to_registry tells
        # "a scan landed after the last adopt" apart from "the store
        # deliberately invalidated that very scan" — an unstamped legacy
        # scan carries no fingerprint to tell them apart by itself.
        self._registry_scan_seen: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=10.0, check_same_thread=False,
                                     isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 10000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        # MCP env values in this DB can themselves be secrets: owner-only
        # file (and WAL sidecars, which carry the same rows).
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(Path(f"{self.path}{suffix}"), 0o600)
            except OSError:
                pass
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
        return engine.strip_secret_keys(dict(config))

    def _latest_scan_row(self, item_kind: str, item_id: str):
        return self._conn.execute(
            "SELECT * FROM connect_scans WHERE item_kind = ? AND item_id = ? "
            "ORDER BY scanned_at DESC, id DESC LIMIT 1", (item_kind, item_id)).fetchone()

    @staticmethod
    def _derived_status(enabled: bool, last_scan) -> str:
        """The page status, same derivation as ``connect.tool_status``: enabled /
        pending_scan / pending_approval / disabled — from stored fields only.
        ``enabled`` shows only while the latest scan is ``safe``: a stored
        flag whose scan turned ``warning`` (or was never scanned) never
        reads as enabled."""
        if last_scan is None:
            return "pending_scan"
        if last_scan["verdict"] != "safe":
            return "disabled"
        return "enabled" if enabled else "pending_approval"

    # ------------------------------------------------------------------ MCP
    def upsert_mcp(self, name: str, kind: str, config: dict | None = None, *,
                   item_id: str | None = None, env: dict | None = None,
                   tools: list | None = None, connection_status: str = "unknown",
                   enabled: bool = False) -> dict:
        """Insert or update one MCP by id. Idempotent: the same id never creates a
        second row, and replaying the same payload leaves the same single row.
        When the update changes the code that runs (command / address / package /
        version / source — the fields ``engine.config_fingerprint`` hashes for
        the enable gate), the old connection probe is stale and is reset
        (``connection_status='unknown'``, ``last_error=''``, ``last_checked_at=None``),
        so the next probe measures the new code. A rename keeps the probe."""
        if not isinstance(name, str) or not name.strip():
            raise ConnectStoreError("cần tên cho MCP")
        name = name.strip()
        if kind not in MCP_KINDS:
            raise ConnectStoreError(f"kind MCP không hỗ trợ: {kind!r} (chỉ {', '.join(MCP_KINDS)})")
        if connection_status not in CONNECTION_STATUSES:
            raise ConnectStoreError(f"trạng thái kết nối không hỗ trợ: {connection_status!r}")
        config = self._clean_config(config)
        # Secret trong config (token remote MCP, ...) không bao giờ vào DB: key
        # sống trong file niêm phong riêng (xem ``delete_mcp`` / router PUT reseal).
        # Router + ``sync_from_registry`` cũng lọc trước — đây là lớp chặn cuối ở
        # biên của store, để store giữ đúng lời hứa "không lưu secret" dù caller
        # nào quên lọc. (Giá trị biến môi trường thì khác: runtime cần để chạy
        # MCP nên vẫn lưu trong DB/gương; public view giấu chúng — xem
        # ``public_mcp``.)
        config = engine.strip_secret_keys(config)
        if kind in ("package", "remote"):
            # Lớp chặn cuối cho path lạc (cùng vai với lọc secret trên):
            # ``path`` chỉ có nghĩa với MCP local/source; package/remote
            # không lưu path dù caller nào gửi kèm (kể cả ``tools.json``
            # sửa tay qua ``sync_from_registry``), để path không lọt vào
            # fingerprint gây quét lại oan.
            config.pop("path", None)
        if kind in ("local", "source"):
            command = config.get("command")
            if (not isinstance(command, list) or not command
                    or not all(isinstance(p, str) and p for p in command)):
                raise ConnectStoreError("MCP local/source cần config.command là danh sách lệnh")
            # Lớp chặn cuối cho path hệ thống (cùng luật cửa API + tầng
            # quét): store không lưu thư mục hệ thống (gốc + thư mục con,
            # symlink giải quyết trước khi so) làm mã nguồn — registry sửa
            # tay path=/etc bị chặn ở đây, sync nhận nó thành mục hỏng
            # đọc được thay vì adopted nguyên trạng.
            path = config.get("path")
            if (isinstance(path, str) and path.strip()
                    and engine.system_source_path(path, self.state_dir)):
                raise ConnectStoreError(
                    "đường dẫn mã nguồn MCP là thư mục hệ thống — khai thư mục chứa mã nguồn MCP")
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
        if env is not None and not isinstance(env, dict):
            raise ConnectStoreError("env phải là dict")
        if tools is not None and not isinstance(tools, (list, tuple)):
            raise ConnectStoreError("tools phải là danh sách")
        env = dict(env or {})
        # F1: biến môi trường có hai nhà lưu — top-level ``env`` và
        # ``config.env`` (form thêm MCP ghi vào ``config.env``). Gộp về một
        # nhà duy nhất là ``env_json`` (``config.env`` mới hơn thì thắng);
        # ``config`` lưu trong DB từ đây không còn key ``env`` nữa. Giá trị
        # vẫn lưu plaintext trong DB/gương (runtime cần để chạy MCP — hiện
        # runtime chưa export chúng, xem ghi chú ở ``public_tool``) và chỉ
        # public view mới giấu chúng. ``env`` không nằm trong
        # ``_SCANNED_CONFIG_KEYS`` nên việc gộp này không đổi fingerprint và
        # không vô hiệu lần quét cũ.
        config_env = config.pop("env", None)
        if isinstance(config_env, dict):
            env = {**env, **{str(k): v for k, v in config_env.items()}}
        tools = [str(t) for t in (tools or [])]
        item_id = item_id or engine.new_tool_id()
        now = self.clock()
        with self._lock:
            row = self._conn.execute("SELECT created_at, kind, config_json "
                                     "FROM connect_mcp WHERE id = ?",
                                     (item_id,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO connect_mcp (" + ",".join(_MCP_COLUMNS) + ") "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (item_id, name, kind, json.dumps(config, ensure_ascii=False),
                     json.dumps(env, ensure_ascii=False), json.dumps(tools, ensure_ascii=False),
                     connection_status, "", None, 1 if enabled else 0, now, now))
            elif (engine.config_fingerprint({"kind": row["kind"],
                                             "config": json.loads(row["config_json"])})
                  != engine.config_fingerprint({"kind": kind, "config": config})):
                # Mã chạy đã đổi: lần kiểm kết nối cũ hết giá trị.
                self._conn.execute(
                    "UPDATE connect_mcp SET name=?, kind=?, config_json=?, env_json=?, "
                    "tools_json=?, connection_status='unknown', last_error='', "
                    "last_checked_at=NULL, enabled=?, updated_at=? WHERE id=?",
                    (name, kind, json.dumps(config, ensure_ascii=False),
                     json.dumps(env, ensure_ascii=False), json.dumps(tools, ensure_ascii=False),
                     1 if enabled else 0, now, item_id))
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

    @staticmethod
    def _json_or(text, default):
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return default
        return value

    def _mcp_row(self, row) -> dict:
        config = self._json_or(row["config_json"], {})
        if not isinstance(config, dict):
            config = {}
        env = self._json_or(row["env_json"], {})
        if not isinstance(env, dict):
            env = {}
        tools = self._json_or(row["tools_json"], [])
        if not isinstance(tools, list):
            tools = []
        last_scan = self._latest_scan_row("mcp", row["id"])
        return {"id": row["id"], "name": row["name"], "kind": row["kind"],
                "config": config,
                "env": env,
                "tools": tools,
                "connection_status": row["connection_status"],
                "last_error": row["last_error"],
                "last_checked_at": row["last_checked_at"],
                "enabled": bool(row["enabled"]),
                "status": self._derived_status(bool(row["enabled"]), last_scan),
                "last_scan": None if last_scan is None else self._scan_row(last_scan),
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def public_mcp(self, row: dict) -> dict:
        """What the browser may see: no secret values in ``config``, environment
        variable *names* only (``env_keys``) — a value may itself be a token.
        Keys are collected from both env homes (``env`` and a legacy
        ``config.env`` left by rows written before the F1 merge in
        ``upsert_mcp``), so an old row still lists its keys without leaking
        any value."""
        out = dict(row)
        raw_config = row.get("config", {})
        config = dict(raw_config) if isinstance(raw_config, dict) else {}
        out["config"] = self._public_config(config)
        out["config"].pop("env", None)  # legacy home — values never leave
        raw_env = row.get("env")
        keys = {str(k) for k in raw_env} if isinstance(raw_env, dict) else set()
        legacy = config.get("env")
        if isinstance(legacy, dict):
            keys.update(str(k) for k in legacy)
        out["env_keys"] = sorted(keys)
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
        if not isinstance(name, str) or not name.strip():
            raise ConnectStoreError("cần tên cho skill")
        if not isinstance(source_path, str) or not source_path.strip():
            raise ConnectStoreError("skill cần file nguồn (source_path)")
        name, source_path = name.strip(), source_path.strip()
        if engine.system_source_path(source_path, self.state_dir):
            raise ConnectStoreError(
                "đường dẫn skill là thư mục hệ thống — khai thư mục chứa skill")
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
                row = dup
            else:
                cursor = self._conn.execute(
                    "INSERT INTO connect_scans (" + ",".join(_SCAN_COLUMNS[1:]) + ") "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (item_kind, item_id, stored, str(verdict), scanner, scanner_version,
                     scanned_version, code_hash, details_text, stamp, self.clock()))
                row = self._conn.execute("SELECT * FROM connect_scans WHERE id = ?",
                                         (cursor.lastrowid,)).fetchone()
            if item_kind in ("mcp", "skill"):
                # Same invariant as the engine's scan merge: enabled ⇒
                # latest scan safe. Judged on the LATEST scan after this
                # recording, so replaying an old warning behind a newer
                # safe scan does not turn the item off, while a fresh
                # (or replayed-latest) warning does — in the same
                # transaction. A safe scan never turns anything on by
                # itself. (Platforms carry no enabled flag in schema
                # v1 — their runtime flag lives in the registry mirror.)
                latest = self._latest_scan_row(item_kind, item_id)
                if latest is not None and latest["verdict"] != "safe":
                    self._conn.execute(
                        f"UPDATE {table} SET enabled=0, updated_at=? WHERE id=?",
                        (self.clock(), item_id))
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
        # Bytes, not str: a stored hash with non-ASCII characters must
        # read as "changed", not raise TypeError.
        return not hmac.compare_digest(stored.encode("utf-8", "surrogatepass"),
                                       current_code_hash.encode("utf-8", "surrogatepass"))

    # ------------------------------------------------------------------ registry adoption
    def _sanitize_broken_mcp_config(self, kind: str, raw) -> dict:
        """The salvageable subset of a malformed registry config: fields that
        are already well-typed for the kind survive (so the owner repairs
        one field, not the whole item); wrong-typed fields and system paths
        are dropped. The result always reads back — a broken item shows as
        broken, never as an HTTP 500."""
        if not isinstance(raw, dict):
            return {}
        cfg = engine.strip_secret_keys({str(k): v for k, v in raw.items()})
        cfg.pop("env", None)
        if kind in ("local", "source"):
            out: dict = {}
            command = cfg.get("command")
            if (isinstance(command, list) and command
                    and all(isinstance(p, str) and p for p in command)):
                out["command"] = list(command)
            path = cfg.get("path")
            if (isinstance(path, str) and path.strip()
                    and not engine.system_source_path(path, self.state_dir)):
                out["path"] = path
            return out
        if kind == "package":
            out = {key: cfg[key] for key in ("ecosystem", "package", "version", "registry")
                   if isinstance(cfg.get(key), str)}
            server_command = cfg.get("server_command")
            if (isinstance(server_command, list) and server_command
                    and all(isinstance(p, str) and p for p in server_command)):
                out["server_command"] = list(server_command)
            return out
        if kind == "remote":
            url = cfg.get("url")
            return {"url": url} if isinstance(url, str) and url.startswith("https://") else {}
        return {}

    def _adopt_broken_mcp(self, tool_id: str, name: str, kind: str, raw_config,
                          env, tools) -> dict:
        """Adopt a malformed registry MCP as a readable broken row: sanitized
        config, disabled, scans cleared (no stale pass can ride along).
        The owner repairs it through the normal edit flow (PUT validates
        the merged config), or deletes it."""
        config = self._sanitize_broken_mcp_config(kind, raw_config)
        env_clean = {str(k): v for k, v in env.items()} if isinstance(env, dict) else {}
        if isinstance(raw_config, dict) and isinstance(raw_config.get("env"), dict):
            env_clean.update({str(k): v for k, v in raw_config["env"].items()})
        tools_clean = [str(t) for t in tools] if isinstance(tools, list) else []
        now = self.clock()
        with self._lock:
            exists = self._conn.execute("SELECT 1 FROM connect_mcp WHERE id = ?",
                                        (tool_id,)).fetchone() is not None
            if not exists:
                self._conn.execute(
                    "INSERT INTO connect_mcp (" + ",".join(_MCP_COLUMNS) + ") "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (tool_id, name, kind, json.dumps(config, ensure_ascii=False),
                     json.dumps(env_clean, ensure_ascii=False),
                     json.dumps(tools_clean, ensure_ascii=False),
                     "unknown", "", None, 0, now, now))
            else:
                self._conn.execute(
                    "UPDATE connect_mcp SET name=?, kind=?, config_json=?, env_json=?, "
                    "tools_json=?, connection_status='unknown', last_error='', "
                    "last_checked_at=NULL, enabled=0, updated_at=? WHERE id=?",
                    (name, kind, json.dumps(config, ensure_ascii=False),
                     json.dumps(env_clean, ensure_ascii=False),
                     json.dumps(tools_clean, ensure_ascii=False), now, tool_id))
        self.clear_scans("mcp", tool_id)
        return self.get_mcp(tool_id)  # type: ignore[return-value]

    def _adopt_broken_skill(self, tool_id: str, name: str) -> dict:
        """Adopt a malformed registry skill as a readable broken row (no
        source path, disabled, scans cleared) — see _adopt_broken_mcp."""
        now = self.clock()
        with self._lock:
            exists = self._conn.execute("SELECT 1 FROM connect_skills WHERE id = ?",
                                        (tool_id,)).fetchone() is not None
            if not exists:
                self._conn.execute(
                    "INSERT INTO connect_skills (" + ",".join(_SKILL_COLUMNS) + ") "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (tool_id, name, "", "", "", 0, now, now))
            else:
                self._conn.execute(
                    "UPDATE connect_skills SET name=?, source_path='', description='', "
                    "version='', enabled=0, updated_at=? WHERE id=?",
                    (name, now, tool_id))
        self.clear_scans("skill", tool_id)
        return self.get_skill(tool_id)  # type: ignore[return-value]

    def _adopt_registry_scan(self, item_kind: str, item_id: str, tool: dict,
                             config: dict) -> None:
        """Adopt a registry ``last_scan`` into the store. A malformed scan
        (unknown verdict, wrong-typed fields) fails closed: the item's
        scans are cleared and it is disabled, so no stale pass survives —
        but adoption itself never crashes the read path."""
        last = tool.get("last_scan")
        if not (isinstance(last, dict) and last.get("verdict") and last.get("scanned_at")):
            return
        findings = last.get("findings", [])
        try:
            self.record_scan(item_kind, item_id, verdict=str(last.get("verdict")),
                             scanner=str(last.get("scanner", "")),
                             scanner_version=str(last.get("scanner_version", "")),
                             scanned_version=str(
                                 config.get("version", "") or tool.get("version", "")),
                             code_hash=str(last.get("code_hash", "")),
                             details={"findings": findings if isinstance(findings, list) else []},
                             scanned_at=str(last.get("scanned_at")))
        except (ConnectStoreError, engine.ConnectError, TypeError, ValueError, AttributeError):
            self.clear_scans(item_kind, item_id)
            try:
                if item_kind == "mcp":
                    self.set_mcp_enabled(item_id, False)
                else:
                    self.set_skill_enabled(item_id, False)
            except ConnectStoreError:
                pass

    def sync_from_registry(self) -> dict:
        """Adopt the live registry (``tools.json``) into this store: every MCP and
        skill becomes (or stays) one row; platforms keep their stored status. One-way
        and idempotent — running it twice changes nothing the second time, and it
        never deletes rows the registry no longer names (deletes stay explicit).
        A malformed registry entry (hand-edited ``config=42``, a system path, a
        wrong-typed command) is adopted as a readable broken row — disabled,
        scans cleared — instead of crashing every read with HTTP 500.

        The whole adopt runs under the engine registry lock: the snapshot
        it loads cannot be swapped mid-adopt by a scan merge or another
        writer, so the store never adopts half of one registry version
        and half of the next."""
        with engine.registry_lock(self.state_dir):
            return self._sync_from_registry_locked()

    def _sync_from_registry_locked(self) -> dict:
        registry = engine.load_registry(self.state_dir)
        counts = {"mcp": 0, "skills": 0, "platforms": 0}
        for tool in registry.get("mcp", []):
            if not isinstance(tool, dict):
                continue
            tool_id = str(tool.get("id") or engine.new_tool_id())
            raw_config = tool.get("config")
            # A secret that leaked into a registry config (legacy) must not
            # move into the database: secrets live only in sealed files.
            config = (engine.strip_secret_keys(
                          {str(k): v for k, v in raw_config.items()})
                      if isinstance(raw_config, dict) else {})
            env = {k: v for k, v in (tool.get("env") or {}).items()} if isinstance(
                tool.get("env"), dict) else {}
            tools_raw = tool.get("tools")
            tools = list(tools_raw) if isinstance(tools_raw, list) else []
            name = str(tool.get("name", tool_id))
            kind = str(tool.get("kind", "local"))
            try:
                self.upsert_mcp(name, kind, config, item_id=tool_id, env=env,
                                tools=tools, enabled=bool(tool.get("enabled")))
            except (ConnectStoreError, engine.ConnectError,
                    TypeError, AttributeError, ValueError):
                self._adopt_broken_mcp(tool_id, name, kind, raw_config, env, tools)
            else:
                self._adopt_registry_scan("mcp", tool_id, tool, config)
            self._note_registry_scan_seen("mcp", tool_id, tool)
            counts["mcp"] += 1
        for tool in registry.get("skills", []):
            if not isinstance(tool, dict):
                continue
            tool_id = str(tool.get("id") or engine.new_tool_id())
            raw_config = tool.get("config")
            config = dict(raw_config) if isinstance(raw_config, dict) else {}
            name = str(tool.get("name", tool_id))
            path_value = config.get("path")
            source_path = (path_value if isinstance(path_value, str)
                           else tool.get("path") if isinstance(tool.get("path"), str) else "")
            description = config.get("description") or tool.get("description", "")
            version = config.get("version") or tool.get("version", "")
            try:
                self.upsert_skill(name, source_path, item_id=tool_id,
                                  description=str(description), version=str(version),
                                  enabled=bool(tool.get("enabled")))
            except (ConnectStoreError, engine.ConnectError,
                    TypeError, AttributeError, ValueError):
                self._adopt_broken_skill(tool_id, name)
            else:
                self._adopt_registry_scan("skill", tool_id, tool, config)
            self._note_registry_scan_seen("skill", tool_id, tool)
            counts["skills"] += 1
        for entry in registry.get("platforms", []):
            if not isinstance(entry, dict):
                continue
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
            if not isinstance(entry, dict):
                out.append({"id": "", "kind": "unknown", "name": "(mục hỏng)",
                            "enabled": False, "config": {}, "lock": None,
                            "last_scan": None})
                continue
            row = rows.pop(str(entry.get("id", "")), None)
            if row is None:
                out.append(dict(entry))
                continue
            merged = dict(entry)
            if kind == "mcp":
                merged.update({"id": row["id"], "name": row["name"], "kind": row["kind"],
                               "config": engine.strip_secret_keys(dict(row["config"])),
                               "env": dict(row["env"]), "tools": list(row["tools"]),
                               "enabled": bool(row["enabled"])})
            else:
                raw_config = entry.get("config", {})
                config = dict(raw_config) if isinstance(raw_config, dict) else {}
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
                          "config": engine.strip_secret_keys(dict(row["config"])),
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
            if not isinstance(entry, dict):
                continue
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
                if not isinstance(merged.get("config"), dict):
                    merged["config"] = {}
                merged["config"]["api_url"] = row["api_url"]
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

    def _note_registry_scan_seen(self, kind: str, tool_id: str, tool: dict) -> None:
        """Remember the registry scan stamp this instance has accounted
        for (adopted, or adopted-as-broken and cleared)."""
        last = tool.get("last_scan") if isinstance(tool, dict) else None
        if isinstance(last, dict) and last.get("scanned_at"):
            self._registry_scan_seen[(kind, tool_id)] = _scan_stamp(last)

    def _adopt_fresh_registry_scans(self, registry: dict) -> None:
        """Adopt scan results the engine wrote to the registry after this
        store last adopted (a scan finishing while a PUT was in flight).

        Without this, :meth:`sync_to_registry` overlays the store's older
        scan state onto the fresh registry entry and the scan result —
        verdict and tool list — is silently lost, the mirror-side twin
        of the scan engine's lost update. Only a scan whose stamp this
        instance has not accounted for counts as fresh: a scan the store
        deliberately invalidated (PUT changed the code, source content
        changed) was already seen at the last adopt and stays
        invalidated. A fresh scan is adopted only when it still covers
        the store row's current code: the stamped ``scan_fingerprint``
        must match the row's config and the stamped ``code_hash`` must
        match the current source."""
        for collection, kind in (("mcp", "mcp"), ("skills", "skill")):
            for entry in registry.get(collection, []):
                if not isinstance(entry, dict):
                    continue
                last = entry.get("last_scan")
                if not (isinstance(last, dict) and last.get("verdict")
                        and last.get("scanned_at")):
                    continue
                tool_id = str(entry.get("id", ""))
                row = self.get_mcp(tool_id) if kind == "mcp" else self.get_skill(tool_id)
                if row is None:
                    continue  # new registry rows are sync_from_registry's job
                stamp = _scan_stamp(last)
                if self._registry_scan_seen.get((kind, tool_id)) == stamp:
                    continue  # accounted for at the last adopt — invalidation stands
                store_latest = self.latest_scan(kind, tool_id)
                if store_latest is not None and _scan_stamp(store_latest) == stamp:
                    self._registry_scan_seen[(kind, tool_id)] = stamp
                    continue  # store already holds exactly this scan
                if kind == "mcp":
                    candidate = {"kind": row["kind"], "config": dict(row["config"]),
                                 "last_scan": last,
                                 "scan_fingerprint": entry.get("scan_fingerprint")}
                else:
                    raw_config = entry.get("config", {})
                    config = dict(raw_config) if isinstance(raw_config, dict) else {}
                    config["path"] = row["source_path"]
                    candidate = {"kind": "skill", "config": config,
                                 "last_scan": last,
                                 "scan_fingerprint": entry.get("scan_fingerprint")}
                stamped = entry.get("scan_fingerprint")
                if stamped is not None and stamped != engine.config_fingerprint(candidate):
                    continue  # scan covered older code; the store's invalidation stands
                if engine.code_hash_stale(candidate, self.state_dir):
                    continue  # source content changed after that scan
                self._adopt_registry_scan(kind, tool_id, entry, candidate["config"])
                self._registry_scan_seen[(kind, tool_id)] = stamp
                if kind == "mcp" and isinstance(entry.get("tools"), list):
                    with self._lock:
                        self._conn.execute(
                            "UPDATE connect_mcp SET tools_json=? WHERE id=?",
                            (json.dumps([str(t) for t in entry["tools"]],
                                        ensure_ascii=False), tool_id))

    def sync_to_registry(self, *, catalogue_ids=(), overrides: dict | None = None) -> dict:
        """Write the merged registry (see :meth:`merged_registry`) to
        ``tools.json`` and return it. ``overrides`` sets registry-only fields
        the store does not model — ``{collection: {id: {field: value}}}``,
        e.g. a remote MCP's ``has_auth`` after resealing, or a platform's
        ``last_check`` after a connection test. This is the only write path
        from the store to ``tools.json`` besides :meth:`set_platform_runtime`.

        The merge-and-save cycle holds the engine registry lock, and
        first adopts any scan result the engine landed in the registry
        since this store last adopted (:meth:`_adopt_fresh_registry_scans`):
        a scan finishing mid-request is merged, never overwritten by the
        mirror write."""
        with engine.registry_lock(self.state_dir):
            self._adopt_fresh_registry_scans(engine.load_registry(self.state_dir))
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
        def apply(registry: dict) -> dict:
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
            return dict(entry)

        # Chu trình đọc-sửa-ghi có khóa như mọi đường ghi registry khác:
        # không ghi đè ảnh chụp cũ lên thay đổi đồng thời.
        return engine.update_registry(self.state_dir, apply)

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
        # File tạm duy nhất theo writer (cùng luật engine._atomic_write_json):
        # file tạm cố định dùng chung làm hai ghi đồng thời mất file tạm
        # của nhau (FileNotFoundError) hoặc công bố file viết dở.
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        fd, temp_name = tempfile.mkstemp(dir=path.parent,
                                         prefix=f".{path.name}.{os.getpid()}.",
                                         suffix=".tmp")
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        except BaseException:
            try:
                temp.unlink()
            except OSError:
                pass
            raise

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
