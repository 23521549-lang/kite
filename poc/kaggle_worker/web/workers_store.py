"""Runtime-state mirror cho trang Worker (trang Worker chi doc, khong ghi config).

Quy uoc giu nguyen (doc tu ``config.py``, ``store.py``, ``gateway.py``, ``web/workers.py``):

- ``config.yaml`` la nguon that duy nhat cho worker (``ProviderConfig`` /
  ``RelayConfig`` / ``LaunchConfig`` / ``PodConfig``). Module nay KHONG doc-ghi
  ``config.yaml``, KHONG sua ``config.py`` / ``store.py`` / ``web/db.py``.
- Secret vao file rieng trong ``secrets/`` (dir 0700, file 0600, ghi atomic
  ``.tmp`` + ``os.replace``) — viec ghi secret van do ``web/workers.py``
  (``write_secret`` / ``add_worker`` / ``update_worker``) lam; o day chi luu
  SHA-256 digest cua worker token, KHONG bao gio luu token dang plaintext.
- SQLite o day chi la ban copy runtime-state, dong bo config -> store bang
  ``sync_config_to_store`` ben scheduler; ham ``WorkersStore.sync_from_config``
  lam dieu tuong tu cho bang mirror cua rieng trang Worker (bao toan trang
  thai heartbeat cu khi sync lai).
- Backup ``config.yaml.bak-<timestamp>`` truoc moi lan ghi + ``validate_config``
  chay truoc khi ghi — van do ``web/workers.py:_save`` lam, khong lap lai o day.

Cach ap dung (apply):
    store = WorkersStore(state_dir / "workers.sqlite3")
    store.sync_from_config(config, now=time.time())
  Tao bang lan dau neu chua co; chay lai tren file cu la idempotent (them cot
  thieu qua ``PRAGMA table_info``, khong xoa hang nao).

Rollback / khong mat du lieu:
  Xoa file ``workers.sqlite3`` la xong. Moi hang trong no deu tai tao duoc tu
  ``config.yaml`` (sync lai) + gateway dang chay (heartbeat / ``/status``) +
  spend ledger (``spend_ledger.SpendStore``). Token plaintext khong nam o day
  nen xoa file khong lam mat kha nang dang nhap cua worker; digest chi can
  nap lai tu file secret khi can doi chieu.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets as token_secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

# Gateway mac dinh: heartbeat het han sau 90 giay (``GatewayConfig.
# heartbeat_timeout_seconds``). Ham ``is_ready`` nhan timeout tu caller de
# khop dung gia tri config dang chay, day chi la gia tri du phong.
DEFAULT_HEARTBEAT_TIMEOUT_SECONDS = 90.0

# Worker token: moi worker 1 token rieng, toi thieu 24 ky tu
# (``token_urlsafe(32)`` cho 43 ky tu, nhu ``web/workers.py:build_provider``).
MIN_TOKEN_LENGTH = 24

# Muse (Meta) di qua sidecar CLIProxyAPI local (quyet dinh 29/11, khoi phuc 30/11
# theo lenh Thuan ~06:28 — bo huong API truc tiep https://api.meta.ai/v1 va huong
# muse-gateway): base http://127.0.0.1:8317/v1, config v8, dang nhap Meta bang
# --meta-login (device-code). Bang cliproxy_sidecar luu ban ghim + trang thai chay
# + email Meta doc tu token sau login.

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class WorkersStoreError(RuntimeError):
    """Trang thai worker trong mirror khong hop le hoac thieu."""


def default_path(state_dir: str | Path) -> Path:
    """File SQLite rieng cua trang Worker (khong dung chung scheduler/web DB)."""
    return Path(state_dir) / "workers.sqlite3"


# ---------------------------------------------------------------------- pure: kind / cap / price
def worker_kind(provider: Any) -> str:
    """Loai worker theo dung luat cua ``web/workers.py:kind_of`` (pull -> kaggle,
    relay co pod -> runpod, relay con lai -> relay.kind)."""
    if provider.adapter == "pull":
        return "kaggle"
    if provider.relay is not None and provider.relay.pod is not None:
        return "runpod"
    return provider.relay.kind if provider.relay is not None else provider.adapter


def _spend_kind(provider: Any) -> str:
    """Loai de tinh tran/gia: kaggle | api (relay khong pod, du kind la openai
    hay anthropic) | runpod. Khac ``worker_kind`` (giu nguyen kind goc)."""
    kind = worker_kind(provider)
    return kind if kind in ("kaggle", "runpod") else "api"


def spend_cap(provider: Any) -> dict[str, Any]:
    """Mot tran chi tieu duy nhat theo loai (trang Worker chi hien 1 muc).

    - Kaggle (pull): quota GPU theo ``quota_gpu_seconds`` -> gio GPU; gia 0 USD
      (mien phi, chi ton quota tuan cua Kaggle).
    - API (relay, khong pod): tran USD — thang neu co ``monthly_cap``, khong thi
      ngay (``daily_cap``), khong co ca hai thi khong tran.
    - RunPod (relay + pod): tran USD nhu API, kem ``price_hour`` USD/gio
      (None = gia do provider bao, Kite khong tu lay gia vendor).
    """
    kind = _spend_kind(provider)
    if kind == "kaggle":
        seconds = provider.quota_gpu_seconds
        return {"kind": kind, "unit": "gpu_hours", "period": "weekly",
                "cap": seconds / 3600.0, "cap_gpu_seconds": seconds,
                "price_usd": 0.0, "note": "Kaggle mien phi; ton quota GPU tuan"}
    relay = provider.relay
    cap: float | None = None
    period: str | None = None
    if relay is not None:
        if relay.monthly_cap is not None:
            cap, period = relay.monthly_cap, "monthly"
        elif relay.daily_cap is not None:
            cap, period = relay.daily_cap, "daily"
    result: dict[str, Any] = {"kind": kind, "unit": "usd", "period": period,
                              "cap": cap, "price_usd": None}
    if kind == "runpod" and relay is not None and relay.pod is not None:
        result["price_hour"] = relay.pod.price_hour
        result["note"] = ("Gia theo gio do provider bao" if relay.pod.price_hour is None
                          else "USD/gio may bat")
    return result


def cap_exceeded(spent: float, cap: dict[str, Any]) -> bool | None:
    """Da vuot tran? None = worker khong co tran (khong ket luan duoc). ``spent``
    phai cung don vi voi tran (USD cho API/RunPod, gio GPU cho Kaggle)."""
    if cap.get("cap") is None:
        return None
    return float(spent) >= float(cap["cap"])


def cap_usage(spent: float, cap: dict[str, Any]) -> dict[str, Any]:
    """Muc dung tran: ``pct`` la None khi khong co tran."""
    if cap.get("cap") is None:
        return {"spent": float(spent), "cap": None, "pct": None,
                "exceeded": None, "unit": cap.get("unit")}
    pct = float(spent) / float(cap["cap"]) * 100.0
    return {"spent": float(spent), "cap": float(cap["cap"]), "pct": pct,
            "exceeded": pct >= 100.0, "unit": cap.get("unit")}


def price_for(provider: Any) -> dict[str, Any]:
    """Gia doc tu config cua worker (read-only). Kite KHONG tu lay gia vendor:
    gia o day la gia chu da dien vao config (preset form chi dien gia tham
    chieu luc tao). Don vi: API USD/1M token in/out/cache; Kaggle 0 USD;
    RunPod USD/gio (None = provider bao)."""
    kind = _spend_kind(provider)
    base: dict[str, Any] = {"kind": kind, "source": "config.yaml",
                            "vendor_fetched": False}
    if kind == "kaggle":
        base.update({"unit": "usd_per_million_tokens", "price_in": 0.0,
                     "price_out": 0.0, "price_cached": 0.0,
                     "note": "Kaggle mien phi; chi phi la quota GPU gio"})
        return base
    relay = provider.relay
    if kind == "runpod" and relay is not None and relay.pod is not None:
        base.update({"unit": "usd_per_hour", "price_hour": relay.pod.price_hour,
                     "note": ("Gia theo gio do provider bao; Kite khong tu lay gia vendor"
                              if relay.pod.price_hour is None else "USD/gio may bat")})
        return base
    base.update({"unit": "usd_per_million_tokens",
                 "price_in": relay.price_in if relay else 0.0,
                 "price_out": relay.price_out if relay else 0.0,
                 "price_cached": relay.price_cached if relay else None,
                 "note": "USD/1M token; gia 0 nghia la chu chua dien"})
    return base


# ---------------------------------------------------------------------- pure: worker token
def new_worker_token() -> str:
    """Token moi cho 1 worker (>= 24 ky tu). Plaintext chi hien 1 lan luc tao
    (``web/workers.py`` tra ve cho chu), khong luu o day."""
    return token_secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    """SHA-256 hex cua token — cung cach ``gateway.ModelGateway._digest`` doi
    chieu ``Authorization: Bearer``."""
    if not isinstance(token, str) or not token:
        raise WorkersStoreError("token phai la chuoi khong rong")
    # surrogatepass: a client token carrying a lone surrogate (JSON
    # "\ud800") digests to a value that matches nothing minted, instead
    # of raising UnicodeEncodeError. Minted tokens are ASCII, so their
    # digests are unchanged.
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


def verify_worker_token(token: Any, digest: str) -> bool:
    """So khop token voi digest bang ``hmac.compare_digest`` (chong timing)."""
    if not isinstance(token, str) or not token or not isinstance(digest, str):
        return False
    return hmac.compare_digest(token_digest(token).encode("utf-8", "surrogatepass"),
                               digest.encode("utf-8", "surrogatepass"))


def token_file_name(worker_id: str) -> str:
    """Ten file secret cua worker token — cung quy uoc ``web/workers.py``."""
    return f"worker_token_{worker_id}"


# ---------------------------------------------------------------------- pure: ready (khong enum)
def is_ready_row(row: dict[str, Any], now: float,
                 heartbeat_timeout_seconds: float = DEFAULT_HEARTBEAT_TIMEOUT_SECONDS) -> bool:
    """READY = heartbeat bao ``ready=true`` trong ``heartbeat_timeout_seconds``
    (mac dinh 90s, lay tu ``GatewayConfig.heartbeat_timeout_seconds``).
    Gateway khong co enum OFFLINE/BUSY/ERROR — ham nay chi tra bool, khong
    dat ten trang thai nao khac; ``busy``/``alive`` doc rieng o ``status_for_ui``."""
    last_seen = row.get("last_seen")
    if not row.get("ready") or last_seen is None:
        return False
    return float(now) - float(last_seen) <= float(heartbeat_timeout_seconds)


def status_for_ui(row: dict[str, Any], now: float,
                  heartbeat_timeout_seconds: float = DEFAULT_HEARTBEAT_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Trang thai de hien: cac bool doc tu gateway (``alive`` = ready + heartbeat
    tuoi; ``busy`` = dang chay job), khong co enum trang thai tu che."""
    last_seen = row.get("last_seen")
    return {
        "worker_id": row["worker_id"],
        "ready": is_ready_row(row, now, heartbeat_timeout_seconds),
        "alive": is_ready_row(row, now, heartbeat_timeout_seconds),
        "busy": bool(row.get("busy")),
        "running": int(row.get("running") or 0),
        "slots": row.get("slots"),
        "loaded_model": row.get("loaded_model"),
        "version": row.get("version"),
        "last_seen": last_seen,
        "seconds_since_heartbeat": (round(float(now) - float(last_seen), 1)
                                    if last_seen is not None else None),
    }


# ---------------------------------------------------------------------- store
_WORKER_COLUMNS: dict[str, str] = {
    "provider_id": "TEXT NOT NULL DEFAULT ''",
    "kind": "TEXT NOT NULL DEFAULT ''",
    "enabled": "INTEGER NOT NULL DEFAULT 0",
    "models_json": "TEXT NOT NULL DEFAULT '[]'",
    "ready": "INTEGER NOT NULL DEFAULT 0",
    "last_seen": "REAL",
    "loaded_model": "TEXT",
    "cached_models_json": "TEXT NOT NULL DEFAULT '[]'",
    "draining": "INTEGER NOT NULL DEFAULT 0",
    "busy": "INTEGER NOT NULL DEFAULT 0",
    "running": "INTEGER NOT NULL DEFAULT 0",
    "slots": "INTEGER",
    "version": "TEXT",
    "updated_at": "REAL NOT NULL DEFAULT 0",
}
# ---------------------------------------------------------------------- CLIProxyAPI sidecar (Muse)
# Khoi phuc 30/11 (lane MUSE-RESTORE): khoi nay da bi lane MUSE-DIRECT xoa khi ghi de
# dong `class WorkersStore:` (30/11 11:25 UTC) — dung lai theo test_workers_store.py
# (config v8, cong 8317, model muse-spark-1.3 / muse-wonder-1.0), muse_sidecar.py
# (upstream router-for-me/CLIProxyAPI, base http://127.0.0.1:8317/v1) va DDL bang
# cliproxy_sidecar trong _migrate.
_SIDECAR_COLUMNS: dict[str, str] = {
    "config_version": "INTEGER NOT NULL DEFAULT 8",
    "pinned_release": "TEXT",
    "binary_sha256": "TEXT",
    "port": "INTEGER NOT NULL DEFAULT 8317",
    "base_url": "TEXT NOT NULL DEFAULT 'http://127.0.0.1:8317/v1'",
    "running": "INTEGER NOT NULL DEFAULT 0",
    "last_checked": "REAL",
    "meta_email": "TEXT",
    "email_source": "TEXT",
    "updated_at": "REAL NOT NULL DEFAULT 0",
}

CLIPROXY_CONFIG_VERSION = 8
CLIPROXY_DEFAULT_PORT = 8317
CLIPROXY_DEFAULT_BASE_URL = "http://127.0.0.1:8317/v1"
CLIPROXY_UPSTREAM = "router-for-me/CLIProxyAPI"
CLIPROXY_MODELS = ("muse-spark-1.3", "muse-wonder-1.0")


class WorkersStore:
    """Mirror runtime-state cua trang Worker trong 1 file SQLite rieng."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, timeout=10.0, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=10000")
        self._migrate()

    def _migrate(self) -> None:
        """Idempotent: tao bang neu chua co, them cot thieu, khong xoa hang."""
        with self._lock:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS worker_state (
                    worker_id TEXT PRIMARY KEY,
                    provider_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 0,
                    models_json TEXT NOT NULL DEFAULT '[]',
                    ready INTEGER NOT NULL DEFAULT 0,
                    last_seen REAL,
                    loaded_model TEXT,
                    cached_models_json TEXT NOT NULL DEFAULT '[]',
                    draining INTEGER NOT NULL DEFAULT 0,
                    busy INTEGER NOT NULL DEFAULT 0,
                    running INTEGER NOT NULL DEFAULT 0,
                    slots INTEGER,
                    version TEXT,
                    updated_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS worker_tokens (
                    worker_id TEXT PRIMARY KEY,
                    token_digest TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    rotated_at REAL
                );
                CREATE TABLE IF NOT EXISTS cliproxy_sidecar (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    config_version INTEGER NOT NULL DEFAULT 8,
                    pinned_release TEXT,
                    binary_sha256 TEXT,
                    port INTEGER NOT NULL DEFAULT 8317,
                    base_url TEXT NOT NULL DEFAULT 'http://127.0.0.1:8317/v1',
                    running INTEGER NOT NULL DEFAULT 0,
                    last_checked REAL,
                    meta_email TEXT,
                    email_source TEXT,
                    updated_at REAL NOT NULL DEFAULT 0
                );
                """)
            for table, columns in (("worker_state", _WORKER_COLUMNS),
                                   ("cliproxy_sidecar", _SIDECAR_COLUMNS)):
                existing = {r["name"] for r in
                            self._db.execute(f"PRAGMA table_info({table})").fetchall()}
                for name, ddl in columns.items():
                    if name not in existing:
                        self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            self._db.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),))
            self._db.execute(
                "INSERT OR IGNORE INTO cliproxy_sidecar (id, config_version, port, base_url, updated_at) "
                "VALUES (1, 8, 8317, 'http://127.0.0.1:8317/v1', ?)", (time.time(),))
            self._db.commit()

    @property
    def schema_version(self) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) if row else 0

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> "WorkersStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ---------------------------------------------------------- config -> mirror
    def sync_from_config(self, config: Any, *, now: float) -> list[dict[str, Any]]:
        """Dong bo config -> mirror (nhu ``sync_config_to_store``): worker moi
        chua ready cho toi heartbeat dau; worker cu giu nguyen ready/last_seen/
        loaded_model/cached_models/busy/running. Chi pull + relay moi co hang."""
        summary: list[dict[str, Any]] = []
        with self._lock:
            for provider in config.providers:
                if provider.adapter not in ("pull", "relay"):
                    continue
                worker_id = provider.effective_worker_id
                previous = self._get_locked(worker_id)
                self._db.execute(
                    """INSERT INTO worker_state (
                        worker_id, provider_id, kind, enabled, models_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(worker_id) DO UPDATE SET
                        provider_id=excluded.provider_id, kind=excluded.kind,
                        enabled=excluded.enabled, models_json=excluded.models_json,
                        updated_at=excluded.updated_at""",
                    (worker_id, provider.id, worker_kind(provider), int(provider.enabled),
                     json.dumps(list(provider.model_ids)), float(now)))
                summary.append({"worker_id": worker_id, "provider_id": provider.id,
                                "kind": worker_kind(provider), "enabled": provider.enabled,
                                "new": previous is None})
            self._db.commit()
        return summary

    # ---------------------------------------------------------- heartbeat / status
    def record_heartbeat(self, worker_id: str, payload: dict[str, Any], *, now: float) -> dict[str, Any]:
        """Ghi 1 heartbeat cua gateway (cung luat loc nhu ``gateway.heartbeat``):
        ready/draining bool, loaded_model chuoi, cached_models list chuoi,
        slots kep 1..8, version cat 40 ky tu. Worker chua sync thi loi."""
        if not isinstance(payload, dict):
            raise WorkersStoreError("heartbeat payload phai la object")
        with self._lock:
            row = self._get_locked(worker_id)
            if row is None:
                raise WorkersStoreError(f"worker {worker_id} chua co trong mirror (sync config truoc)")
            loaded = payload.get("loaded_model")
            cached = payload.get("cached_models", [])
            slots = payload.get("slots", 1)
            version = payload.get("version")
            self._db.execute(
                """UPDATE worker_state SET ready=?, draining=?, loaded_model=?,
                   cached_models_json=?, slots=?, version=?, last_seen=?, updated_at=?
                   WHERE worker_id=?""",
                (int(bool(payload.get("ready", False))), int(bool(payload.get("draining", False))),
                 loaded if isinstance(loaded, str) and loaded else None,
                 json.dumps([m for m in cached if isinstance(m, str)]
                            if isinstance(cached, list) else []),
                 min(max(slots, 1), 8) if isinstance(slots, int) and not isinstance(slots, bool) else 1,
                 version[:40] if isinstance(version, str) and version else None,
                 float(now), float(now), worker_id))
            self._db.commit()
            updated = self._get_locked(worker_id)
            assert updated is not None
            return updated

    def record_gateway_status(self, status: dict[str, Any], *, now: float) -> int:
        """Ghi ``ModelGateway.status()``: moi worker trong status cap nhat
        busy/running/slots/loaded_model/version; ``alive`` cua gateway (= ready
        + heartbeat tuoi) duoc luu thanh ready + last_seen suy tu
        ``seconds_since_heartbeat``. Worker la trong status thi giu nguyen."""
        workers = (status or {}).get("workers") or []
        count = 0
        with self._lock:
            for seen in workers:
                if not isinstance(seen, dict) or not seen.get("worker_id"):
                    continue
                row = self._get_locked(str(seen["worker_id"]))
                if row is None:
                    continue
                gap = seen.get("seconds_since_heartbeat")
                last_seen = (float(now) - float(gap)) if isinstance(gap, (int, float)) else row.get("last_seen")
                self._db.execute(
                    """UPDATE worker_state SET ready=?, busy=?, running=?, slots=?,
                       loaded_model=?, version=?, last_seen=?, updated_at=? WHERE worker_id=?""",
                    (int(bool(seen.get("alive"))), int(bool(seen.get("busy"))),
                     int(seen.get("running") or 0), seen.get("slots"),
                     seen.get("loaded_model"), seen.get("version"),
                     last_seen, float(now), str(seen["worker_id"])))
                count += 1
            self._db.commit()
        return count

    # ---------------------------------------------------------- read
    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["models"] = json.loads(data.pop("models_json") or "[]")
        data["cached_models"] = json.loads(data.pop("cached_models_json") or "[]")
        for key in ("enabled", "ready", "draining", "busy"):
            data[key] = bool(data[key])
        return data

    def _get_locked(self, worker_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM worker_state WHERE worker_id=?", (worker_id,)).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def get_worker(self, worker_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._get_locked(worker_id)

    def list_workers(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM worker_state ORDER BY worker_id").fetchall()
        return [self._row_to_dict(row) for row in rows]

    def is_ready(self, worker_id: str, *, now: float,
                 heartbeat_timeout_seconds: float = DEFAULT_HEARTBEAT_TIMEOUT_SECONDS) -> bool:
        row = self.get_worker(worker_id)
        if row is None:
            return False
        return is_ready_row(row, now, heartbeat_timeout_seconds)

    def status_for_ui(self, worker_id: str, *, now: float,
                      heartbeat_timeout_seconds: float = DEFAULT_HEARTBEAT_TIMEOUT_SECONDS) -> dict[str, Any] | None:
        row = self.get_worker(worker_id)
        if row is None:
            return None
        return status_for_ui(row, now, heartbeat_timeout_seconds)

    # ---------------------------------------------------------- worker token digest
    def set_token_digest(self, worker_id: str, token: str, *, now: float) -> str:
        """Luu digest cua token moi (xoay token): plaintext khong vao DB.
        Token < 24 ky tu bi tu choi."""
        if not isinstance(token, str) or len(token) < MIN_TOKEN_LENGTH:
            raise WorkersStoreError(f"worker token phai dai it nhat {MIN_TOKEN_LENGTH} ky tu")
        digest = token_digest(token)
        with self._lock:
            if self._get_locked(worker_id) is None:
                raise WorkersStoreError(f"worker {worker_id} chua co trong mirror (sync config truoc)")
            previous = self._db.execute(
                "SELECT token_digest FROM worker_tokens WHERE worker_id=?", (worker_id,)).fetchone()
            self._db.execute(
                """INSERT INTO worker_tokens (worker_id, token_digest, created_at, rotated_at)
                   VALUES (?, ?, ?, NULL)
                   ON CONFLICT(worker_id) DO UPDATE SET token_digest=excluded.token_digest,
                   rotated_at=excluded.created_at""",
                (worker_id, digest, float(now)))
            self._db.commit()
            _ = previous
        return digest

    def verify_stored_token(self, worker_id: str, token: Any) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT token_digest FROM worker_tokens WHERE worker_id=?", (worker_id,)).fetchone()
        if row is None:
            return False
        return verify_worker_token(token, row["token_digest"])

    # ---------------------------------------------------------- CLIProxyAPI sidecar
    def record_sidecar_pinned(self, release: str, binary_sha256: str, *, now: float) -> dict[str, Any]:
        """Ghim ban release + hash binary cua sidecar. Ten release va hash phai
        do chu ghi ro (doc tu release da tai ve); khong doan, khong de trong."""
        if not isinstance(release, str) or not release.strip():
            raise WorkersStoreError("pinned_release phai la ten release da ghim (vd v0.x.y), khong de trong")
        if not isinstance(binary_sha256, str) or not _SHA256.fullmatch(binary_sha256.lower()):
            raise WorkersStoreError("binary_sha256 phai la 64 ky tu hex SHA-256 cua binary da tai ve")
        with self._lock:
            self._db.execute(
                "UPDATE cliproxy_sidecar SET pinned_release=?, binary_sha256=?, updated_at=? WHERE id=1",
                (release.strip(), binary_sha256.lower(), float(now)))
            self._db.commit()
            return self.get_sidecar_status()

    def record_sidecar_status(self, *, running: bool, now: float,
                              last_checked: float | None = None) -> dict[str, Any]:
        """Trang thai chay cua sidecar (kiem bang GET <base_url>/models)."""
        with self._lock:
            self._db.execute(
                "UPDATE cliproxy_sidecar SET running=?, last_checked=?, updated_at=? WHERE id=1",
                (int(bool(running)), float(last_checked if last_checked is not None else now),
                 float(now)))
            self._db.commit()
            return self.get_sidecar_status()

    def set_meta_email(self, email: str, *, source: str, now: float) -> dict[str, Any]:
        """Email Meta da dang nhap — chi doc tu token sau khi login xong
        (``source`` phai la ``"token"``). Khong nhan email go tay: go tay
        (``source`` khac) bi tu choi de trang Worker khong hien email chua
        kiem chung."""
        if source != "token":
            raise WorkersStoreError('meta_email chi duoc ghi khi doc tu token sau login (source="token")')
        if not isinstance(email, str) or not _EMAIL.fullmatch(email.strip()):
            raise WorkersStoreError("meta_email phai la dia chi email hop le doc tu token")
        with self._lock:
            self._db.execute(
                "UPDATE cliproxy_sidecar SET meta_email=?, email_source=?, updated_at=? WHERE id=1",
                (email.strip(), source, float(now)))
            self._db.commit()
            return self.get_sidecar_status()

    def get_sidecar_status(self) -> dict[str, Any]:
        with self._lock:
            row = self._db.execute("SELECT * FROM cliproxy_sidecar WHERE id=1").fetchone()
        if row is None:  # khong xay ra sau _migrate, phong thu
            return {"config_version": CLIPROXY_CONFIG_VERSION, "pinned_release": None,
                    "binary_sha256": None, "port": CLIPROXY_DEFAULT_PORT,
                    "base_url": CLIPROXY_DEFAULT_BASE_URL, "running": False,
                    "last_checked": None, "meta_email": None, "email_source": None}
        data = dict(row)
        data.pop("id", None)
        data["running"] = bool(data["running"])
        data["upstream"] = CLIPROXY_UPSTREAM
        data["models"] = list(CLIPROXY_MODELS)
        return data
