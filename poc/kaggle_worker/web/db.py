"""The web's own tables (SQLAlchemy Core): the account, sessions, login attempts, audit log, repositories,
settings. SQLite under the state folder by default; Postgres when ``kite web serve --db`` names one
(the compose deployment). Workers, tasks, the journal, memory and bench stay where Kite keeps them
(config.yaml with 0600 secret files, the task store, the journal files): CLI and web never disagree.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import time
from typing import Any, Callable

from sqlalchemy import (Boolean, Column, Float, Integer, MetaData, String, Table, Text, UniqueConstraint,
                        case, create_engine, delete, event, func, insert, select, text, update)

SCHEMA_VERSION = 2
metadata = MetaData()

users = Table(
    "users", metadata,
    Column("id", Integer, primary_key=True),
    Column("username", String(64), unique=True, nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("totp_secret", Text, nullable=False),          # sealed (security.Sealer)
    Column("totp_pending", Text),                         # sealed; a new secret until its first code is confirmed
    Column("totp_last", Integer, nullable=False, default=0),
    Column("failed", Integer, nullable=False, default=0),
    Column("locked_until", Float, nullable=False, default=0.0),
    Column("created_at", Float, nullable=False),
    Column("password_changed_at", Float, nullable=False),
)
sessions = Table(
    "sessions", metadata,
    Column("id", String(64), primary_key=True),           # SHA-256 of the cookie's token
    Column("user_id", Integer, nullable=False),
    Column("csrf", String(64), nullable=False),
    Column("created_at", Float, nullable=False),
    Column("last_seen", Float, nullable=False),
    Column("ip", String(64), nullable=False, default=""),
    Column("agent", String(200), nullable=False, default=""),
)
recovery_codes = Table(
    "recovery_codes", metadata,
    Column("id", Integer, primary_key=True),
    Column("user_id", Integer, nullable=False, index=True),
    Column("code_hash", String(64), nullable=False),     # security.recovery_digest of the code
    Column("created_at", Float, nullable=False),
    Column("used_at", Float),                            # set once, when the code logs its owner in
    # One row per (account, code): a duplicated digest would let one code
    # sign in twice, breaking the one-time promise. Fresh databases get the
    # constraint from create_all; databases that predate it get the same
    # guarantee from the idempotent ensure-step in Store.migrate (schema
    # version 3 already belongs to environments_store, so this is not a
    # numbered migration — see _ensure_recovery_unique).
    UniqueConstraint("user_id", "code_hash", name="uq_recovery_codes_user_code_hash"),
)
login_attempts = Table(
    "login_attempts", metadata,
    Column("id", Integer, primary_key=True),
    Column("ts", Float, nullable=False, index=True),
    Column("ip", String(64), nullable=False),
    Column("username", String(64), nullable=False),
    Column("ok", Boolean, nullable=False),
)
audit_log = Table(
    "audit_log", metadata,
    Column("id", Integer, primary_key=True),
    Column("ts", Float, nullable=False, index=True),
    Column("username", String(64), nullable=False),
    Column("ip", String(64), nullable=False),
    Column("action", String(64), nullable=False),
    Column("target", String(200), nullable=False, default=""),
    Column("ok", Boolean, nullable=False),
    Column("detail", Text, nullable=False, default="{}"),
)
repos = Table(
    "repos", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(100), unique=True, nullable=False),
    Column("path", Text, nullable=False),                 # folder on this machine (a clone, or the repo itself)
    Column("url", Text, nullable=False, default=""),      # where it comes from (GitHub...), for the owner
    Column("description", Text, nullable=False, default=""),  # F4: what the repo is for, written by the owner
    Column("created_at", Float, nullable=False),
)
settings = Table(
    "settings", metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text, nullable=False),
)
schema_version = Table("schema_version", metadata, Column("version", Integer, nullable=False))

# Each step takes the schema from version N-1 to N; the first is create_all.
def _migrate_v2_add_repo_description(conn) -> None:
    """v1 -> v2 (F4): the environment description the owner writes for a repo."""
    conn.execute(text("ALTER TABLE repos ADD COLUMN description TEXT NOT NULL DEFAULT ''"))


MIGRATIONS: list[Callable[[Any], None]] = [_migrate_v2_add_repo_description]


def _ensure_recovery_unique(conn) -> None:
    """Give ``recovery_codes`` its UNIQUE(user_id, code_hash) guarantee on a
    database that predates the constraint in the table definition.

    This is an idempotent ensure-step, not a numbered migration: schema
    version 3 already belongs to ``environments_store`` (its module
    docstring warns the two must be reconciled before db.py gains a v3 of
    its own), so a versioned step here would be skipped on every database
    environments already stamped 3. Running on every ``migrate()`` — the
    same pattern environments uses — keeps the guarantee on old and new
    databases alike. Duplicate digests (only reachable by writing the
    table directly; production sets are de-duplicated at generation) are
    collapsed first, keeping a spent row over an unspent one so a code
    that was already used stays used."""
    rows = conn.execute(select(recovery_codes.c.id, recovery_codes.c.user_id,
                               recovery_codes.c.code_hash, recovery_codes.c.used_at)
                        .order_by(recovery_codes.c.id)).all()
    groups: dict[tuple[int, str], list] = {}
    for row in rows:
        groups.setdefault((row.user_id, row.code_hash), []).append(row)
    drop: list[int] = []
    for group in groups.values():
        if len(group) < 2:
            continue
        spent = [row for row in group if row.used_at is not None]
        keep = spent[0] if spent else group[0]
        drop.extend(row.id for row in group if row.id != keep.id)
    if drop:
        conn.execute(delete(recovery_codes).where(recovery_codes.c.id.in_(drop)))
    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_recovery_codes_user_code_hash "
                      "ON recovery_codes (user_id, code_hash)"))


@dataclass(frozen=True)
class User:
    id: int
    username: str
    password_hash: str
    totp_secret: str
    totp_pending: str | None
    totp_last: int
    failed: int
    locked_until: float


def _sqlite_file(url: str) -> Path | None:
    """The file behind a sqlite URL (None for :memory:/non-sqlite)."""
    if not url.startswith("sqlite:///"):
        return None
    raw = url[len("sqlite:///"):].split("?", 1)[0]
    if not raw or raw == ":memory:":
        return None
    return Path("/" + raw) if url.startswith("sqlite:////") else Path(raw)


def _tighten_sqlite_files(db_file: Path | None) -> None:
    """The web DB holds password hashes, sealed TOTP secrets, session
    digests and the audit log: keep the file (and its WAL sidecars, which
    carry the same rows) owner-only."""
    if db_file is None:
        return
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(Path(f"{db_file}{suffix}"), 0o600)
        except OSError:
            pass


def connect(url: str):
    db_file = _sqlite_file(url)
    if db_file is not None:
        # Create/tighten before SQLite opens it, so the file is never
        # loose for a window (SQLite would otherwise use the umask).
        try:
            fd = os.open(db_file, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
        except OSError:
            pass  # an unwritable path fails properly at first use, as before
    engine = create_engine(url, future=True, pool_pre_ping=True)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _pragmas(connection, _record):       # one writer at a time, readers do not wait
            cursor = connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()
            _tighten_sqlite_files(db_file)
    return engine


def sqlite_url(path: Path) -> str:
    return f"sqlite:///{Path(path).resolve()}"


class Store:
    """Every query the web makes, in one place."""

    def __init__(self, engine, *, clock: Callable[[], float] = time.time) -> None:
        self.engine, self.clock = engine, clock

    def migrate(self) -> int:
        metadata.create_all(self.engine)
        with self.engine.begin() as conn:
            row = conn.execute(select(schema_version.c.version)).first()
            version = row[0] if row else 0
            if row is None:
                conn.execute(insert(schema_version).values(version=SCHEMA_VERSION))
                return SCHEMA_VERSION
            for step in MIGRATIONS[version - 1:]:     # future schema changes
                step(conn)
            _ensure_recovery_unique(conn)
            if version != SCHEMA_VERSION:
                conn.execute(update(schema_version).values(version=SCHEMA_VERSION))
        return SCHEMA_VERSION

    # ------------------------------------------------------------------ users
    @staticmethod
    def _user(row) -> User | None:
        return None if row is None else User(row.id, row.username, row.password_hash, row.totp_secret,
                                             row.totp_pending, row.totp_last, row.failed, row.locked_until)

    def user_by_name(self, username: str) -> User | None:
        with self.engine.connect() as conn:
            return self._user(conn.execute(select(users).where(users.c.username == username)).first())

    def user(self, user_id: int) -> User | None:
        with self.engine.connect() as conn:
            return self._user(conn.execute(select(users).where(users.c.id == user_id)).first())

    def user_count(self) -> int:
        with self.engine.connect() as conn:
            return conn.execute(select(func.count()).select_from(users)).scalar_one()

    def create_user(self, username: str, password_hash: str, totp_sealed: str) -> int:
        now = self.clock()
        with self.engine.begin() as conn:
            return conn.execute(insert(users).values(
                username=username, password_hash=password_hash, totp_secret=totp_sealed, totp_last=0, failed=0,
                locked_until=0.0, created_at=now, password_changed_at=now)).inserted_primary_key[0]

    def update_user(self, user_id: int, **values) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(users).where(users.c.id == user_id).values(**values))

    def claim_totp_counter(self, user_id: int, counter: int) -> bool:
        """Spend one TOTP counter: True only for the first caller to claim it.

        One atomic UPDATE guarded on ``totp_last < counter`` — never
        verify-then-write from a snapshot: two sign-ins racing with the same
        code both verify against the old ``totp_last``, and only the claim
        decides which one the code belongs to. The loser is a replay."""
        with self.engine.begin() as conn:
            claimed = conn.execute(update(users).where(
                (users.c.id == user_id) & (users.c.totp_last < counter)).values(totp_last=counter))
            return claimed.rowcount == 1

    def register_failure(self, user_id: int, *, now: float, lock_after: int,
                         lock_seconds: float) -> bool:
        """One more wrong try against the account, counted atomically.

        The increment and the lock decision happen inside one UPDATE, so
        parallel guesses cannot lose each other's increments the way a
        read-modify-write from a stale snapshot does (twelve simultaneous
        wrong passwords once left ``failed`` at 1 and the account unlocked).
        A lock that has already expired starts the count from zero. True
        when this try locks the account; the caller audits the lock."""
        expired = (users.c.locked_until > 0) & (users.c.locked_until <= now)
        new_failed = case((expired, 1), else_=users.c.failed + 1)
        new_locked_until = case((new_failed >= lock_after, now + lock_seconds),
                                (expired, 0.0), else_=users.c.locked_until)
        with self.engine.begin() as conn:
            conn.execute(update(users).where(users.c.id == user_id)
                         .values(failed=new_failed, locked_until=new_locked_until))
            row = conn.execute(select(users.c.failed).where(users.c.id == user_id)).first()
            return row is not None and row.failed >= lock_after

    def promote_totp_pending(self, user_id: int, pending_sealed: str, counter: int) -> bool:
        """Make the pending TOTP secret the live one, but only if it is still
        the pending secret the caller verified a code against. The compare
        runs inside the UPDATE, so a cancel (or a fresh begin) landing between
        the caller's read and this write wins: the row no longer matches,
        nothing is stored, and the caller must refuse the confirmation
        instead of promoting a key its owner already cancelled. Returns True
        when the promotion happened."""
        with self.engine.begin() as conn:
            result = conn.execute(
                update(users)
                .where(users.c.id == user_id, users.c.totp_pending == pending_sealed)
                .values(totp_secret=pending_sealed, totp_pending=None, totp_last=counter,
                        failed=0, locked_until=0.0))
            return result.rowcount == 1

    # ------------------------------------------------------------------ sessions
    def add_session(self, sid: str, user_id: int, csrf: str, ip: str, agent: str) -> None:
        now = self.clock()
        with self.engine.begin() as conn:
            conn.execute(insert(sessions).values(id=sid, user_id=user_id, csrf=csrf, created_at=now, last_seen=now,
                                                 ip=ip[:64], agent=agent[:200]))

    def session(self, sid: str):
        with self.engine.connect() as conn:
            return conn.execute(select(sessions).where(sessions.c.id == sid)).first()

    def touch_session(self, sid: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(sessions).where(sessions.c.id == sid).values(last_seen=self.clock()))

    def drop_session(self, sid: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(sessions).where(sessions.c.id == sid))

    def update_session_fingerprint(self, sid: str, ip: str, agent: str) -> None:
        """Adopt the address/browser a session is now seen from (after a successful re-authentication):
        the drift check in the web compares every request against these stored values."""
        with self.engine.begin() as conn:
            conn.execute(update(sessions).where(sessions.c.id == sid).values(ip=ip[:64], agent=agent[:200]))

    # ------------------------------------------------------------------ recovery codes
    def replace_recovery_codes(self, user_id: int, code_hashes: list[str]) -> None:
        """A fresh set replaces the old one whole (a new 2FA key retires the previous codes).

        Duplicate digests in the input collapse to one row (the table's
        UNIQUE(user_id, code_hash) would refuse them anyway, and one code
        must never sign in twice); an empty set simply clears the old one."""
        now = self.clock()
        unique = list(dict.fromkeys(code_hashes))
        with self.engine.begin() as conn:
            conn.execute(delete(recovery_codes).where(recovery_codes.c.user_id == user_id))
            if unique:
                conn.execute(insert(recovery_codes),
                             [{"user_id": user_id, "code_hash": h, "created_at": now, "used_at": None}
                              for h in unique])

    def use_recovery_code(self, user_id: int, code_hash: str) -> bool:
        """Spend one code: True only the first time its digest is presented.

        One atomic UPDATE keyed on (user_id, code_hash, used_at IS NULL) —
        never SELECT-then-UPDATE by row id: on SQLite a whole-set replace
        (DELETE + INSERT) reuses row ids, so an id captured before the
        replace can land on a brand-new code, letting the retired code in
        and burning a fresh one. Keyed on the digest, a spend racing a
        replace either lands on the old set before it is deleted or
        matches nothing in the new set. Exactly one updated row is a
        spend; the UNIQUE(user_id, code_hash) constraint keeps it that
        way."""
        with self.engine.begin() as conn:
            spent = conn.execute(update(recovery_codes).where(
                (recovery_codes.c.user_id == user_id) & (recovery_codes.c.code_hash == code_hash)
                & recovery_codes.c.used_at.is_(None)).values(used_at=self.clock()))
            return spent.rowcount == 1

    def recovery_codes_left(self, user_id: int) -> int:
        with self.engine.connect() as conn:
            return conn.execute(select(func.count()).select_from(recovery_codes).where(
                (recovery_codes.c.user_id == user_id) & recovery_codes.c.used_at.is_(None))).scalar_one()

    def drop_sessions(self, user_id: int, *, keep: str | None = None) -> int:
        with self.engine.begin() as conn:
            query = delete(sessions).where(sessions.c.user_id == user_id)
            if keep:
                query = query.where(sessions.c.id != keep)
            return conn.execute(query).rowcount

    def list_sessions(self, user_id: int) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(sessions).where(sessions.c.user_id == user_id)
                                .order_by(sessions.c.last_seen.desc())).all()
        return [{"id": r.id[:12], "created_at": r.created_at, "last_seen": r.last_seen, "ip": r.ip, "agent": r.agent}
                for r in rows]

    def prune_sessions(self, *, idle: float, absolute: float) -> None:
        now = self.clock()
        with self.engine.begin() as conn:
            conn.execute(delete(sessions).where((sessions.c.last_seen < now - idle)
                                                | (sessions.c.created_at < now - absolute)))
            conn.execute(delete(login_attempts).where(login_attempts.c.ts < now - 30 * 86400))

    # ------------------------------------------------------------------ login attempts
    def attempt(self, ip: str, username: str, ok: bool) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(login_attempts).values(ts=self.clock(), ip=ip[:64], username=username[:64], ok=ok))

    def failures_from(self, ip: str, seconds: float) -> int:
        with self.engine.connect() as conn:
            return conn.execute(select(func.count()).select_from(login_attempts).where(
                (login_attempts.c.ip == ip) & (login_attempts.c.ok.is_(False))
                & (login_attempts.c.ts >= self.clock() - seconds))).scalar_one()

    # ------------------------------------------------------------------ audit
    def audit(self, username: str, ip: str, action: str, target: str = "", ok: bool = True,
              detail: dict | None = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(audit_log).values(
                ts=self.clock(), username=username[:64], ip=ip[:64], action=action[:64], target=str(target)[:200],
                ok=ok, detail=json.dumps(detail or {}, ensure_ascii=False, default=str)[:4000]))

    def audit_rows(self, limit: int = 100, before: float | None = None) -> list[dict]:
        query = select(audit_log).order_by(audit_log.c.ts.desc()).limit(max(1, min(limit, 500)))
        if before is not None:
            query = query.where(audit_log.c.ts < before)
        with self.engine.connect() as conn:
            rows = conn.execute(query).all()
        return [{"ts": r.ts, "username": r.username, "ip": r.ip, "action": r.action, "target": r.target,
                 "ok": r.ok, "detail": json.loads(r.detail or "{}")} for r in rows]

    # ------------------------------------------------------------------ repos and settings
    def repo_rows(self) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(repos).order_by(repos.c.name)).all()
        return [{"id": r.id, "name": r.name, "path": r.path, "url": r.url,
                 "description": getattr(r, "description", "") or "", "created_at": r.created_at} for r in rows]

    def set_repo_description(self, repo_id: int, description: str) -> bool:
        """Save the owner's description for one environment; False when the id is unknown."""
        with self.engine.begin() as conn:
            return conn.execute(update(repos).where(repos.c.id == repo_id)
                                .values(description=description)).rowcount > 0

    def add_repo(self, name: str, path: str, url: str = "") -> int:
        with self.engine.begin() as conn:
            return conn.execute(insert(repos).values(name=name, path=path, url=url,
                                                     created_at=self.clock())).inserted_primary_key[0]

    def drop_repo(self, repo_id: int) -> bool:
        with self.engine.begin() as conn:
            return conn.execute(delete(repos).where(repos.c.id == repo_id)).rowcount > 0

    def setting(self, key: str, default: Any = None) -> Any:
        with self.engine.connect() as conn:
            row = conn.execute(select(settings.c.value).where(settings.c.key == key)).first()
        return default if row is None else json.loads(row[0])

    def set_setting(self, key: str, value: Any) -> None:
        text = json.dumps(value, ensure_ascii=False)
        with self.engine.begin() as conn:
            if conn.execute(update(settings).where(settings.c.key == key).values(value=text)).rowcount == 0:
                conn.execute(insert(settings).values(key=key, value=text))
