"""Provider and Worker tabs: the workers as config.yaml has them, merged with what the gateway sees, and
the edits the web makes to config.yaml (validated first, a backup kept, keys in 0600 files).

The config file stays the one source of truth, so ``kite worker ...`` on the command line and the web
always show the same workers. A change takes effect when the gateway restarts (``/api/system/restart``).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import math
import os
from datetime import datetime
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable
from urllib.parse import urlparse

from ..config import ConfigError, validate_config
from ..relay import ANTHROPIC_VERSION
from .workers_store import new_worker_token, token_digest, worker_kind

TYPES = ("kaggle", "openai", "anthropic", "runpod", "muse")
_ID = re.compile(r"^[a-z][a-z0-9-]{1,62}$")

# Muse qua sidecar CLIProxyAPI (quyết định 29/11, khôi phục 30/11 — lệnh Thuận 30/11 ~06:28
# bỏ hướng API trực tiếp https://api.meta.ai/v1 và hướng muse-gateway): relay kind openai
# trỏ tới sidecar local http://127.0.0.1:8317/v1, khóa là khóa client do Kite sinh
# (xem muse_sidecar.py: BASE_URL — giữ đồng bộ với giá trị này). Giá 0/token vì gọi qua
# gói đăng ký Meta của chủ, không theo token. Chỉ model Standard: bản -contributor để Meta
# dùng prompt/code để huấn luyện, Kite từ chối nó (config.py đã chặn -contributor khi validate).
MUSE_BASE_URL = "http://127.0.0.1:8317/v1"
MUSE_MODELS = ("muse-spark-1.3", "muse-wonder-1.0")
# PROVIDER_TYPES cố tình không thêm "muse": test_web.py pin danh sách 4 loại của form API-key
# chung; worker Muse tạo qua form device-code riêng (type "muse" ở body) — xem
# _build_muse_provider và web/workers_api.py (route device-code login của Muse).

PROVIDER_TYPES = [
    {"type": "kaggle", "label": "Kaggle", "cost": "miễn phí, quota GPU theo tuần",
     "fields": ["id", "owner", "models", "kernel", "kaggle_api_token", "via", "idle_minutes"],
     "secrets": ["kaggle_api_token"],
     "note": "Kite tạo worker token; dán nó vào Kaggle Secrets tên KITE_WORKER_TOKEN, rồi dán ô khởi động "
             "(kite worker stub) vào notebook."},
    {"type": "openai", "label": "OpenAI-compatible", "cost": "theo token",
     "fields": ["id", "base_url", "models", "api_key", "price_in", "price_cached", "price_out", "daily_cap",
                "monthly_cap", "concurrency"],
     "secrets": ["api_key"],
     "note": "OpenAI, OpenRouter, Groq, DeepSeek, Gemini, vLLM, Ollama, llama-server..."},
    {"type": "anthropic", "label": "Anthropic (Claude)", "cost": "theo token",
     "fields": ["id", "models", "api_key", "price_in", "price_cached", "price_out", "daily_cap", "monthly_cap",
                "concurrency"],
     "secrets": ["api_key"], "note": ""},
    {"type": "runpod", "label": "Máy GPU thuê (RunPod)", "cost": "theo giờ máy bật",
     "fields": ["id", "pod_id", "port", "models", "runpod_api_key", "api_key", "price_hour", "idle_minutes",
                "daily_cap", "monthly_cap", "concurrency"],
     "secrets": ["runpod_api_key", "api_key"],
     "note": "Tạo sẵn pod chạy vLLM hoặc llama-server; Kite chỉ bật và tắt nó."},
]
SECRET_FIELDS = ("api_key", "runpod_api_key", "kaggle_api_token")

try:
    from .presets import PROVIDER_PRESETS
except ImportError:  # the brand catalog (presets.py) is optional: without it every relay is "custom"
    PROVIDER_PRESETS = []


def kind_of(provider) -> str:
    """The worker kind — one rule, owned by ``workers_store.worker_kind``
    (pull -> kaggle, relay with a pod -> runpod, else the relay kind)."""
    return worker_kind(provider)


def brand_for(provider, presets=PROVIDER_PRESETS) -> str:
    """The brand a worker belongs to, derived — never stored in config. A pod is RunPod whatever
    its (auto-derived proxy) URL says; a relay is the preset whose base_url has the same host;
    an unmatched relay host is a custom endpoint; a pull worker is Kaggle."""
    relay = provider.relay
    if relay is not None and relay.pod is not None:
        return "RunPod"
    if relay is not None and relay.base_url:
        if relay.base_url.rstrip("/") == MUSE_BASE_URL:
            return "Meta (Muse)"
        host = urlparse(relay.base_url).hostname
        if host:
            for preset in presets:
                if urlparse(str(preset.get("base_url") or "")).hostname == host:
                    return str(preset.get("label") or preset.get("brand") or host)
            return f"Tùy chỉnh ({host})"
    if provider.adapter == "pull":
        return "Kaggle"
    kind = kind_of(provider)
    label = next((t["label"] for t in PROVIDER_TYPES if t["type"] == kind), None)
    return label or kind


# ---------------------------------------------------------------- gateway restart pending (bền qua reload)
# Gateway chỉ nạp worker lúc khởi động, nên đổi ``enabled`` trong config chưa có hiệu lực
# cho tới khi gateway khởi động lại. Trạng thái "chưa áp dụng" phải bền qua reload trang
# và qua cả lúc gateway không trả lời (F-C1, review s3): web giữ một file state nhỏ cạnh
# config — tập worker gateway nạp lần cuối quan sát được (``last_loaded`` + hash của nó)
# và các worker đang lệch (``pending``). Cờ pending xóa khi gateway trả lời với tập nạp
# khớp tập enabled trong config (đã khởi động lại và nạp config mới), hoặc khi chủ gạt
# ngược về đúng trạng thái gateway đang nạp (config khớp lại ``last_loaded``).
RESTART_STATE_FILE = "gateway_restart.json"

# Việc 8: observe/note read-modify-write this state file. They used to be
# atomic by accident (synchronous on the event loop); now that callers run
# them in threads, one lock keeps the read-modify-write indivisible — the
# save path shares one temp file name, so interleaved writers could tear it.
import threading as _threading

_RESTART_STATE_LOCK = _threading.Lock()


def _restart_state_path(state_dir: Path) -> Path:
    return Path(state_dir) / RESTART_STATE_FILE


def _load_restart_state(state_dir: Path) -> dict:
    try:
        data = json.loads(_restart_state_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    pending = data.get("pending")
    last_loaded = data.get("last_loaded")
    return {
        "pending": {str(k): v for k, v in pending.items() if isinstance(v, dict)} if isinstance(pending, dict) else {},
        "last_loaded": sorted(str(x) for x in last_loaded) if isinstance(last_loaded, list) else None,
        "last_loaded_at": data.get("last_loaded_at") if isinstance(data.get("last_loaded_at"), (int, float)) else None,
        "last_loaded_hash": data.get("last_loaded_hash") if isinstance(data.get("last_loaded_hash"), str) else None,
    }


def _save_restart_state(state_dir: Path, state: dict) -> None:
    # Best effort: the pending flag is advisory state rebuilt from the
    # next gateway observation, so an IO failure here (temp path blocked,
    # disk full) must not 500 the read pages that reconcile it (A8).
    try:
        path = _restart_state_path(state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_0600(path, (json.dumps(state, ensure_ascii=False) + "\n").encode("utf-8"))
    except OSError:
        pass


def _worker_ids(config, *, enabled_only: bool = False) -> set[str]:
    return {p.effective_worker_id for p in config.providers
            if p.adapter in ("pull", "relay") and (p.enabled or not enabled_only)}


def _loaded_hash(worker_ids) -> str:
    import hashlib

    return hashlib.sha256(",".join(sorted(worker_ids)).encode("utf-8")).hexdigest()


def _reconcile_restart_state(state: dict, config, now: float) -> dict:
    """Pending = worker mà config enabled lệch với tập gateway nạp gần nhất đã biết.

    Worker bị xóa khỏi config mà gateway còn nạp vẫn tính pending (cần restart để gỡ);
    gạt ngược về trạng thái gateway đang nạp thì lệch hết và pending tự xóa."""
    basis = set(state["last_loaded"]) if state.get("last_loaded") is not None else None
    if basis is None:
        return state
    enabled = _worker_ids(config, enabled_only=True)
    old = state.get("pending") or {}
    pending: dict[str, dict] = {}
    for wid in sorted(_worker_ids(config) | basis):
        cfg_enabled = wid in enabled
        if cfg_enabled != (wid in basis):
            since = (old.get(wid) or {}).get("since")
            pending[wid] = {"enabled": cfg_enabled,
                            "since": float(since) if isinstance(since, (int, float)) else now}
    state["pending"] = pending
    return state


def _restart_report(state: dict, gateway_reachable: bool) -> dict:
    pending = dict(state.get("pending") or {})
    return {"restart_needed": bool(pending), "pending": pending,
            "gateway_reachable": gateway_reachable, "last_loaded": state.get("last_loaded")}


def observe_gateway_status(state_dir: Path, config, status: dict | None, *, now: float | None = None) -> dict:
    """Ghi nhận một lần đọc trạng thái gateway và đối chiếu pending.

    Gateway trả lời: cập nhật ``last_loaded`` (chỉ khi tập nạp đổi) rồi reconcile —
    tập nạp khớp config enabled thì pending xóa (gateway đã nạp config mới). Gateway
    không trả lời (``status`` None): giữ nguyên ``last_loaded`` và vẫn reconcile theo
    nó, nên pending sống qua reload và cả thay đổi config lúc gateway đang tắt cũng
    hiện đúng; trạng thái worker lúc này là "unknown", không khẳng định theo gateway."""
    now = time.time() if now is None else now
    with _RESTART_STATE_LOCK:
        state = _load_restart_state(state_dir)
        before = json.dumps(state, sort_keys=True)
        # Chỉ một status dict có danh sách workers mới là bằng chứng về tập
        # nạp (cùng luật ``worker_rows`` của U1): workers dạng lạ (số/chuỗi/
        # dict/thiếu khóa) hay status không phải dict thì giữ nguyên
        # ``last_loaded`` — biến nó thành tập rỗng là khẳng định sai rằng
        # gateway không nạp worker nào (pending restart bật oan), và lặp
        # qua một số nguyên còn ném TypeError thành 500 (U5 Pha 4).
        workers_list = status.get("workers") if isinstance(status, dict) else None
        if isinstance(workers_list, list):
            loaded = {str(w["worker_id"]) for w in workers_list
                      if isinstance(w, dict) and w.get("worker_id")}
            if state.get("last_loaded") is None or loaded != set(state["last_loaded"]):
                state["last_loaded"] = sorted(loaded)
                state["last_loaded_at"] = now
                state["last_loaded_hash"] = _loaded_hash(loaded)
        _reconcile_restart_state(state, config, now)
        if json.dumps(state, sort_keys=True) != before:
            _save_restart_state(state_dir, state)
        return _restart_report(state, isinstance(status, dict))


def note_worker_config_changed(state_dir: Path, config, changed_worker_id: str | None = None,
                               *, now: float | None = None) -> dict:
    """Sau khi web ghi config worker (thêm/sửa/xóa): đặt cờ pending bền.

    Đã biết gateway nạp gì (``last_loaded``): reconcile ngay — đổi enabled lệch với
    gateway thì pending đặt, gạt ngược về trạng thái gateway đang nạp thì pending xóa.
    Chưa từng thấy gateway trả lời: ghi pending cho đúng worker vừa đổi (không biết
    gateway đang nạp gì nên restart là cách chắc chắn áp dụng)."""
    now = time.time() if now is None else now
    with _RESTART_STATE_LOCK:
        state = _load_restart_state(state_dir)
        if state.get("last_loaded") is None:
            if changed_worker_id:
                pending = dict(state.get("pending") or {})
                since = (pending.get(changed_worker_id) or {}).get("since")
                pending[changed_worker_id] = {
                    "enabled": changed_worker_id in _worker_ids(config, enabled_only=True),
                    "since": float(since) if isinstance(since, (int, float)) else now}
                state["pending"] = pending
                _save_restart_state(state_dir, state)
            return _restart_report(state, False)
        _reconcile_restart_state(state, config, now)
        _save_restart_state(state_dir, state)
        return _restart_report(state, False)


# ---------------------------------------------------------------- reading
def worker_rows(config, status: dict | None, ledger, auto_click: Callable[[str], bool],
                restart_pending: dict | None = None, gateway_reachable: bool | None = None) -> list[dict]:
    """One row per pull or relay worker: config, what the gateway sees, spend against caps.

    ``restart_pending`` is the durable pending map from :func:`observe_gateway_status`;
    without it the pending flag is derived from the live mismatch (config enabled vs
    gateway loaded) while the gateway answers. ``gateway_state`` is ``"unknown"``
    whenever the gateway does not answer or answers without a usable worker
    list — the row then affirms nothing about the gateway side (``in_gateway``
    stays False for older readers, but the state is unknown, not "off")."""
    # Status dùng được khi là dict có danh sách workers: mục hỏng trong
    # danh sách bị bỏ qua (không KeyError), còn status thiếu danh sách
    # thì không khẳng định được phía gateway — gateway_state "unknown"
    # như khi gateway không trả lời, không phải "not_loaded" (U1 Pha 4:
    # ba cổng chat-ready phải nhất quán "không có bằng chứng thì không
    # chặn").
    workers_list = status.get("workers") if isinstance(status, dict) else None
    status_usable = isinstance(workers_list, list)
    live = {str(w["worker_id"]): w for w in (workers_list if status_usable else [])
            if isinstance(w, dict) and w.get("worker_id")}
    reachable = status is not None if gateway_reachable is None else gateway_reachable
    rows = []
    for p in config.providers:
        if p.adapter not in ("pull", "relay"):
            continue
        wid = p.effective_worker_id
        seen = live.get(wid, {})
        kind = kind_of(p)
        day, month = ledger.spent(wid) if ledger is not None else (0.0, 0.0)
        if restart_pending is not None:
            pending = wid in restart_pending
        else:
            pending = reachable and bool(p.enabled) != (wid in live)
        # Gateway fields are normalized to the FE types, never copied
        # verbatim: a garbled status (NaN heartbeat, string running, a
        # switch/start dict carrying foreign keys) must not break the
        # page's JSON or smuggle keys the row contract never promised
        # (A8, Pha 4; same law as the U5 job-count guard in app.py).
        def _count(value: Any) -> int:
            return (max(0, int(value)) if isinstance(value, (int, float))
                    and not isinstance(value, bool) and math.isfinite(value) else 0)

        def _num_or_none(value: Any) -> float | None:
            return (float(value) if isinstance(value, (int, float))
                    and not isinstance(value, bool) and math.isfinite(value) else None)

        def _text_or_none(value: Any) -> str | None:
            return value if isinstance(value, str) else None

        switch = seen.get("switch")
        launch = seen.get("launch")
        row: dict[str, Any] = {
            "id": wid, "type": kind, "brand": brand_for(p, PROVIDER_PRESETS),
            "label": p.label,
            "enabled": p.enabled, "owner": p.owner, "models": list(p.model_ids),
            "concurrency": p.concurrency, "alive": bool(seen.get("alive")), "busy": bool(seen.get("busy")),
            "running": _count(seen.get("running", 0)),
            "slots": (_count(seen["slots"]) if seen.get("slots") is not None else None),
            "loaded_model": _text_or_none(seen.get("loaded_model")),
            "version": _text_or_none(seen.get("version")), "draining": bool(seen.get("draining")),
            "seconds_since_heartbeat": _num_or_none(seen.get("seconds_since_heartbeat")),
            "switch": ({"on": bool(switch.get("on", True)), "auto": bool(switch.get("auto", True))}
                       if isinstance(switch, dict) else {"on": True, "auto": True}),
            # Kaggle autostart or pod state (launcher.report's fixed keys).
            "start": ({"state": _text_or_none(launch.get("state")),
                       "seconds": _num_or_none(launch.get("seconds")),
                       "detail": _text_or_none(launch.get("detail")),
                       "kernel": _text_or_none(launch.get("kernel")),
                       "version": _text_or_none(launch.get("version")),
                       "kaggle": _text_or_none(launch.get("kaggle")),
                       "kaggle_seconds": _num_or_none(launch.get("kaggle_seconds")),
                       "reason": _text_or_none(launch.get("reason")),
                       "idle_minutes": _num_or_none(launch.get("idle_minutes")),
                       "token": _text_or_none(launch.get("token")),
                       "failures": _count(launch.get("failures", 0)),
                       "url": _text_or_none(launch.get("url"))}
                      if isinstance(launch, dict) else None),
            "spend": {"today_usd": round(day, 4), "month_usd": round(month, 4)},
            "in_gateway": wid in live,
            "restart_needed": pending,
            "gateway_state": ("loaded" if wid in live else "not_loaded") if (reachable and status_usable) else "unknown",
        }
        if p.launch is not None:
            row["kaggle"] = {"kernel": p.launch.kernel, "via": p.launch.via, "notebook": p.launch.notebook,
                             "idle_minutes": p.launch.idle_minutes, "auto_click": auto_click(wid),
                             "gpu_hours": p.quota_gpu_seconds / 3600,
                             "url": f"https://www.kaggle.com/code/{p.launch.kernel}/edit"}
        if p.adapter == "pull":
            # Trần quota GPU ở cấp hàng cho mọi worker pull: worker Kaggle
            # không có notebook tự bật (không launch) vẫn phải hiện đúng
            # trần đã lưu trong form sửa, không rơi về mặc định 30 giờ.
            row["gpu_hours"] = p.quota_gpu_seconds / 3600
        if p.relay is not None:
            r = p.relay
            row["api"] = {"kind": r.kind, "base_url": r.base_url, "stream": r.stream,
                          "price": {"input": r.price_in, "output": r.price_out, "cached": r.price_cached},
                          "caps": {"daily_usd": r.daily_cap, "monthly_usd": r.monthly_cap},
                          "upstream": dict(r.upstream)}
            if r.pod is not None:
                row["pod"] = {"provider": r.pod.provider, "id": r.pod.pod_id, "port": r.pod.port,
                              "price_hour": r.pod.price_hour, "idle_minutes": r.pod.idle_minutes}
        rows.append(row)
    return rows


# ---------------------------------------------------------------- writing config.yaml
def _load(path: Path) -> dict:
    import yaml

    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)


def _atomic_write_0600(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` atomically at 0600.

    The temp file is unique per write (mkstemp: O_EXCL, 0600 from birth), so
    a planted ``<name>.tmp`` symlink is never written through, a pre-existing
    loose temp never loosens the result, and two writers never share a temp.
    A failed write removes its temp instead of leaving a copy behind."""
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _backup_0600(path: Path, backup: Path) -> None:
    """Copy ``path`` to ``backup`` at 0600 (atomic; the source's mtime kept).

    A plain copy2 would give the backup the source's mode — a config that
    was 0644 left a world-readable backup next to it."""
    source_stat = path.stat()
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{backup.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream, path.open("rb") as source:
            shutil.copyfileobj(source, stream)
        os.utime(temp, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
        os.replace(temp, backup)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _save(path: Path, raw: dict) -> Path:
    import yaml

    validate_config(raw)
    # Microsecond suffix: with second resolution only, two saves in the same second
    # overwrote each other (config.yaml.bak-<timestamp>), losing the older backup.
    backup = path.with_name(f"{path.name}.bak-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}")
    _backup_0600(path, backup)
    text = (json.dumps(raw, ensure_ascii=False, indent=2) + "\n" if path.suffix == ".json"
            else yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
    _atomic_write_0600(path, text.encode("utf-8"))
    return backup


SEALED_PREFIX = "kite-sealed:v1:"


def write_secret(path: Path, value: str, sealer=None) -> None:
    """A key in its own 0600 file (atomic; the folder 0700). The value never goes back to the browser.

    With a ``sealer`` (the web's AES-256-GCM Sealer) the content is sealed under the web key and
    marked with :data:`SEALED_PREFIX`, so a copy of the secrets folder alone does not hand the keys
    over. Without one (the CLI) the file keeps the legacy plaintext form ``resolve_secret`` reads.
    Readers that meet the prefix must unseal with the same key — see :func:`read_secret`."""
    content = value.strip()
    if sealer is not None:
        content = SEALED_PREFIX + sealer.seal(content)
    if path.parent.is_symlink():
        raise ConfigError(f"{path.parent} là symlink; thư mục secrets phải là thư mục thật")
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    _atomic_write_0600(path, (content + "\n").encode("utf-8"))


def read_secret(path: Path, sealer=None) -> str:
    """What a secret file holds. A sealed file needs the sealer that sealed it. A legacy plaintext
    file read with a sealer is rewritten sealed — the migration to sealed-at-rest happens on the
    first read through the web layer, with permissions unchanged."""
    if path.is_symlink():
        raise ConfigError(f"{path.name} là symlink; file secret của Kite phải là file thật 0600")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            text = stream.read().strip()
    except OSError as exc:
        raise ConfigError(f"không đọc được file secret {path.name}") from exc
    if text.startswith(SEALED_PREFIX):
        if sealer is None:
            raise ConfigError(f"{path.name} đã được niêm phong (sealed); cần khóa web để đọc")
        try:
            return sealer.unseal(text[len(SEALED_PREFIX):])
        except Exception as exc:
            raise ConfigError(f"{path.name} đã bị sửa hoặc khóa web không khớp; từ chối đọc") from exc
    if sealer is not None and text:
        write_secret(path, text, sealer=sealer)
    return text


# ---------------------------------------------------------------- Kaggle token, minted before the worker exists
# The Kaggle form's Step 1 shows the KITE_WORKER_TOKEN before Step 2 creates the worker, so the
# token is minted first (POST /api/workers/kaggle/token, web/workers_api.py) and only its SHA-256
# digest is kept here until the worker is created. The plaintext token is shown to the owner
# exactly once by that endpoint and is never written to this file.
PENDING_KAGGLE_TOKENS_FILE = "kaggle_pending_tokens.json"
PENDING_KAGGLE_TOKEN_TTL_SECONDS = 24 * 3600   # a minted token not used within a day lapses
MAX_PENDING_KAGGLE_TOKENS = 10                # the oldest mint lapses when the list would grow past this


def _token_digest(token: str) -> str:
    """SHA-256 hex of a token — ``workers_store.token_digest`` (the same digest
    ``gateway._digest`` uses); kept as a name so the pending-token helpers below
    read the same way they always did."""
    return token_digest(token)


def _pending_tokens_path(state_dir: Path) -> Path:
    return Path(state_dir) / PENDING_KAGGLE_TOKENS_FILE


def _load_pending_tokens(state_dir: Path) -> list[dict]:
    try:
        data = json.loads(_pending_tokens_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [e for e in data if isinstance(e, dict) and isinstance(e.get("digest"), str)]


def _save_pending_tokens(state_dir: Path, entries: list[dict]) -> None:
    path = _pending_tokens_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_0600(path, (json.dumps(entries, ensure_ascii=False) + "\n").encode("utf-8"))


def mint_kaggle_token(state_dir: Path) -> str:
    """Mint a Kaggle worker token before the worker exists: the token is returned once; only its
    SHA-256 digest is kept (with the mint time) until creation redeems it."""
    token = new_worker_token()
    now = time.time()
    entries = [e for e in _load_pending_tokens(state_dir)
               if now - float(e.get("created_at") or 0) <= PENDING_KAGGLE_TOKEN_TTL_SECONDS]
    entries.append({"digest": _token_digest(token), "created_at": now})
    _save_pending_tokens(state_dir, entries[-MAX_PENDING_KAGGLE_TOKENS:])
    return token


def has_pending_kaggle_token(state_dir: Path, token: str) -> bool:
    """True when this token was minted and not yet redeemed or lapsed (constant-time digest match)."""
    if not isinstance(token, str) or not token:
        return False
    digest = _token_digest(token)
    now = time.time()
    # Bytes, not str: a stored digest with non-ASCII characters (edited
    # state file) must read as "no match", not raise TypeError.
    return any(hmac.compare_digest(str(e.get("digest") or "").encode("utf-8", "surrogatepass"),
                                   digest.encode("utf-8", "surrogatepass"))
               and now - float(e.get("created_at") or 0) <= PENDING_KAGGLE_TOKEN_TTL_SECONDS
               for e in _load_pending_tokens(state_dir))


def consume_pending_kaggle_token(state_dir: Path, token: str) -> bool:
    """Redeem a minted token (one use): drop its digest. False when it was never minted / already used."""
    digest = _token_digest(token) if isinstance(token, str) and token else ""
    entries = _load_pending_tokens(state_dir)
    kept = [e for e in entries if not hmac.compare_digest(
        str(e.get("digest") or "").encode("utf-8", "surrogatepass"),
        digest.encode("utf-8", "surrogatepass"))]
    if len(kept) == len(entries):
        return False
    _save_pending_tokens(state_dir, kept)
    return True


def _int_field(value: Any, name: str) -> int:
    """An integer form field: a wrong JSON type is a ConfigError (400), never
    a TypeError escaping the route as a 500. Numeric strings keep working
    (the form may send them); booleans and non-integral numbers do not."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ConfigError(f"{name} phải là số nguyên")
    try:
        number = int(value) if not isinstance(value, str) else int(value.strip())
    except (ValueError, OverflowError):
        # OverflowError: int(float("inf")) — a JSON Infinity must be a 400,
        # not a 500 escaping past the app's ValueError handler.
        raise ConfigError(f"{name} phải là số nguyên") from None
    if isinstance(value, float) and value != number:
        raise ConfigError(f"{name} phải là số nguyên")
    return number


def _float_field(value: Any, name: str) -> float:
    """A numeric form field (price/cap): wrong type, non-numeric text and
    non-finite values are a ConfigError (400), never a 500 or a stored inf."""
    import math

    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ConfigError(f"{name} phải là số")
    try:
        number = float(value)
    except ValueError:
        raise ConfigError(f"{name} phải là số") from None
    if not math.isfinite(number):
        raise ConfigError(f"{name} phải là số hữu hạn")
    return number


def _concurrency(body: dict, default: int) -> int:
    raw = body.get("concurrency")
    if raw is None or raw == 0 or raw == "":
        return default
    return _int_field(raw, "concurrency")


def _secret_value(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{name} phải là chuỗi")
    value = value.strip()
    if not value:
        raise ConfigError(f"{name} không được để trống")
    if _has_control_chars(value):
        # A key pasted with a stray newline can never ride an HTTP header:
        # refuse it at write time, not only in the connection probe, or the
        # worker is created broken (every gateway call fails on the header).
        raise ConfigError(f"{name} chứa ký tự điều khiển (vd xuống dòng) nên không dùng được — "
                          "dán lại không kèm ký tự lạ")
    return value


def _models(items: Any) -> tuple[list[str], dict[str, str]]:
    if items is None:
        raise ConfigError("cần ít nhất một model")
    if not isinstance(items, (list, tuple)):
        raise ConfigError("models phải là danh sách tên model")
    names, upstream = [], {}
    for item in items:
        if not isinstance(item, str):
            raise ConfigError("models phải là danh sách tên model (mỗi model là một chuỗi)")
        name, _, target = item.partition("=")
        if name.strip():
            names.append(name.strip())
            if target.strip():
                upstream[name.strip()] = target.strip()
    if not names:
        raise ConfigError("cần ít nhất một model")
    return names, upstream


def _caps(body: dict) -> dict:
    # An empty cap field means "not filled in" (no cap), like the form's
    # blank NumberInput; anything else typed must be a finite number.
    return {k: _float_field(body[f], f) for k, f in (("daily_usd", "daily_cap"), ("monthly_usd", "monthly_cap"))
            if body.get(f) is not None and not (isinstance(body.get(f), str) and not body[f].strip())}


def _display_label(body: dict) -> str | None:
    """The display name to store, if the owner typed one; None means 'show the id'."""
    label = body.get("label")
    if label is None:
        return None
    if not isinstance(label, str):
        raise ConfigError("label phải là chuỗi")
    return label.strip() or None


def _muse_models(body: dict) -> list[str]:
    """The Muse models for a worker: both Standard models by default, or the owner's subset.
    A -contributor model is refused here as well as by validate_config."""
    wanted_raw = body.get("models") or []
    if not isinstance(wanted_raw, (list, tuple)):
        raise ConfigError("models phải là danh sách tên model")
    if any(not isinstance(m, str) for m in wanted_raw):
        raise ConfigError("models phải là danh sách tên model (mỗi model là một chuỗi)")
    wanted = [m.strip() for m in wanted_raw if m.strip()]
    if not wanted:
        return list(MUSE_MODELS)
    bad = [m for m in wanted if m not in MUSE_MODELS]
    if bad:
        raise ConfigError("worker Muse chỉ dùng model Standard: " + ", ".join(MUSE_MODELS) +
                          f" (không nhận: {', '.join(bad)}; bản -contributor để Meta dùng code để huấn luyện)")
    return wanted


def _is_muse_provider(provider: dict) -> bool:
    """A stored provider whose relay is the local CLIProxyAPI sidecar."""
    relay = provider.get("relay") or {}
    return str(relay.get("base_url") or "").rstrip("/") == MUSE_BASE_URL


def _build_muse_provider(body: dict, secrets_dir: Path) -> tuple[dict, dict[Path, str], dict]:
    """A Muse worker: an OpenAI-compatible relay at the local CLIProxyAPI sidecar.

    The sidecar key is generated by Kite (``new_worker_token``) and sealed into the
    worker's 0600 secret file like every other API key; it is returned once in the
    report (the sidecar's ``access.api-keys`` entry) and never logged. It is NOT the
    owner's Meta credential — that lives in the sidecar's auth dir, minted by
    ``--meta-login``. The price is 0/token: calls through the sidecar ride the owner's
    Muse subscription (see ``muse_sidecar.py``).

    The form (demo moi-truong-kite, Meta) collects the gateway address and the
    sidecar key it prefilled from GET /api/workers/muse/sidecar/key, so both may
    arrive in ``body``: a supplied key becomes the worker's key (the sidecar
    already accepts it — no realignment surprise), and a supplied address must
    be the sidecar's own — a Muse worker is sidecar-bound by definition
    (``_is_muse_provider``), so another gateway is refused here with the reason
    instead of silently stored as something else.
    """
    wid = str(body.get("id") or "")
    names = _muse_models(body)
    supplied_base = str(body.get("base_url") or "").strip().rstrip("/")
    if supplied_base and supplied_base != MUSE_BASE_URL:
        raise ConfigError(f"worker Muse dùng sidecar CLIProxyAPI {MUSE_BASE_URL}: "
                          "địa chỉ gateway phải là địa chỉ sidecar trên máy này")
    supplied_key = _secret_value(body["api_key"], "api_key").strip() if body.get("api_key") else ""
    if supplied_key and len(supplied_key) < 24:
        raise ConfigError("khóa sidecar phải dài ít nhất 24 ký tự")
    api_key = supplied_key or new_worker_token()
    files = {secrets_dir / f"api_key_{wid}": api_key}
    relay: dict[str, Any] = {"kind": "openai", "base_url": MUSE_BASE_URL,
                             "price": {"input": 0, "output": 0}}
    if _caps(body):
        relay["caps"] = _caps(body)
    provider: dict[str, Any] = {
        "id": wid, "adapter": "relay", "enabled": True, "owner": "self", "model": names[0],
        "models": names[1:], "capabilities": ["coding"],
        "quota": {"gpu_seconds": 0, "concurrency": _concurrency(body, 2)},
        "secrets": {"api_key": f"file:{secrets_dir / f'api_key_{wid}'}"}, "relay": relay}
    label = _display_label(body)
    if label is not None:
        provider["label"] = label
    report: dict[str, Any] = {
        "added": wid, "type": "muse", "api_key": api_key,
        "next": "Khởi động sidecar CLIProxyAPI rồi đăng nhập Meta (--meta-login); "
                "khởi động lại gateway để gateway nhận worker mới.",
        "pricing": "0/token — gọi qua gói đăng ký (subscription) Muse của chủ, không tính theo token"}
    return provider, files, report


def build_provider(body: dict, raw: dict, secrets_dir: Path,
                   pre_minted_token: str | None = None) -> tuple[dict, dict[Path, str], dict]:
    """The config entry for a new worker, the key files to write, and what to tell the owner.

    ``pre_minted_token`` is a Kaggle token minted at the form's Step 1 (POST
    /api/workers/kaggle/token) and already verified against its stored digest by ``add_worker``;
    without one a fresh token is made here, as before.
    """
    kind, wid = body.get("type"), str(body.get("id") or "")
    if kind not in TYPES:
        raise ConfigError(f"type phải là một trong: {', '.join(TYPES)}")
    if not _ID.fullmatch(wid):
        raise ConfigError("id chỉ gồm chữ thường, số và '-', bắt đầu bằng chữ (ví dụ kaggle-han, openrouter)")
    if any(wid in (p.get("id"), p.get("worker_id")) for p in raw.get("providers") or []):
        raise ConfigError(f"worker {wid} đã có")
    # A secret typed for another worker kind is refused, never silently
    # dropped: the owner typed it expecting it stored (API lane A5).
    allowed_secrets = {"kaggle": {"kaggle_api_token", "worker_token"},
                       "openai": {"api_key"}, "anthropic": {"api_key"},
                       "runpod": {"api_key", "runpod_api_key"}, "muse": {"api_key"}}[kind]
    for field in (*SECRET_FIELDS, "worker_token"):
        if body.get(field) and field not in allowed_secrets:
            raise ConfigError(f"{field} không áp dụng cho worker loại {kind}")
    files: dict[Path, str] = {}
    report: dict[str, Any] = {"added": wid, "type": kind}
    concurrency = _concurrency(body, 1 if kind == "kaggle" else 2)
    if kind == "kaggle":
        template = next((p for p in raw.get("providers") or [] if p.get("adapter") == "pull"), None)
        names = body.get("models") or (
            [template["model"], *(template.get("models") or [])] if template else [])
        names, _ = _models(names)
        # A token minted at Step 1 arrives here already verified by add_worker; without one
        # a fresh token is made, as before.
        token = pre_minted_token or new_worker_token()
        files[secrets_dir / f"worker_token_{wid}"] = token
        report["worker_token"] = token
        report["next"] = ("Dán worker_token vào Kaggle (Add-ons → Secrets) tên KITE_WORKER_TOKEN, bật cho notebook; "
                          "dán ô khởi động (kite worker stub) vào notebook; khởi động lại gateway.")
        # Trần quota GPU (giờ) chủ nhập ở Bước 2 của form Kaggle: quota tuần
        # Kite tự đặt cho worker này (quota.gpu_seconds), mặc định 30 giờ như
        # quota tuần của Kaggle. Không gửi thì giữ quota của worker mẫu.
        quota = dict((template or {}).get("quota") or {"gpu_seconds": 108000, "concurrency": 1})
        if body.get("gpu_hours") is not None:
            quota["gpu_seconds"] = _gpu_seconds(body["gpu_hours"])
        provider: dict[str, Any] = {
            "id": wid, "adapter": "pull", "enabled": True, "owner": str(body.get("owner") or "self"),
            "model": names[0], "models": names[1:],
            "capabilities": (template or {}).get("capabilities") or ["coding"],
            "quota": quota,
            "secrets": {"worker_token": f"file:{secrets_dir / f'worker_token_{wid}'}"}}
        if template and template.get("roles"):
            provider["roles"] = template["roles"]
        label = _display_label(body)
        if label is not None:
            provider["label"] = label
        if body.get("kernel"):
            if not body.get("kaggle_api_token"):
                raise ConfigError("tự bật notebook cần Kaggle API token (kaggle.com/settings → API)")
            path = secrets_dir / f"kaggle_api_token_{wid}"
            files[path] = _secret_value(body["kaggle_api_token"], "kaggle_api_token")
            provider["secrets"]["kaggle_api_token"] = f"file:{path}"
            idle = body.get("idle_minutes")
            provider["launch"] = {"kernel": body["kernel"],
                                  "idle_minutes": _int_field(idle, "idle_minutes") if idle else 30,
                                  "token": "per-launch", "via": body.get("via") or "api"}
        return provider, files, report
    if kind == "muse":
        return _build_muse_provider(body, secrets_dir)
    names, upstream = _models(body.get("models"))
    relay: dict[str, Any] = {"kind": "openai" if kind == "runpod" else kind}
    supplied_base = str(body.get("base_url") or "").strip()
    if supplied_base and kind != "runpod":
        relay["base_url"] = supplied_base
    if upstream:
        relay["upstream"] = upstream
    if _caps(body):
        relay["caps"] = _caps(body)
    secrets: dict[str, str] = {}
    if kind == "runpod":
        if not body.get("runpod_api_key"):
            raise ConfigError("máy RunPod cần RunPod API key (quyền pods:write)")
        port = body.get("port")
        idle = body.get("idle_minutes")
        relay["pod"] = {"provider": "runpod", "id": body.get("pod_id"),
                        "port": _int_field(port, "port") if port else 8000,
                        "idle_minutes": _int_field(idle, "idle_minutes") if idle else 30}
        if supplied_base and relay["pod"]["id"]:
            # A pod's address follows from its id and port (config derives
            # the proxy URL); a different base_url would send the pod's key
            # to another host, so it is refused instead of stored (A5).
            derived = f"https://{relay['pod']['id']}-{relay['pod']['port']}.proxy.runpod.net/v1"
            if supplied_base.rstrip("/") != derived:
                raise ConfigError("worker RunPod dùng địa chỉ proxy suy ra từ pod id và cổng "
                                  f"({derived}): không đặt base_url riêng")
        if body.get("price_hour") is not None:
            relay["pod"]["price_hour"] = _float_field(body["price_hour"], "price_hour")
        relay["timeout_seconds"] = 1800
        path = secrets_dir / f"runpod_api_key_{wid}"
        files[path] = _secret_value(body["runpod_api_key"], "runpod_api_key")
        secrets["runpod_api_key"] = f"file:{path}"
    else:
        relay["price"] = {"input": _float_field(body.get("price_in") or 0, "price_in"),
                          "output": _float_field(body.get("price_out") or 0, "price_out")}
        if body.get("price_cached") is not None and body.get("price_cached") != "":
            relay["price"]["cached"] = _float_field(body["price_cached"], "price_cached")
        if (relay["price"]["input"] or relay["price"]["output"]) and not _caps(body):
            report["warning"] = "worker trả tiền chưa có hạn mức chi theo ngày hoặc tháng"
    if body.get("api_key"):
        path = secrets_dir / f"api_key_{wid}"
        files[path] = _secret_value(body["api_key"], "api_key")
        secrets["api_key"] = f"file:{path}"
    # NOTE for Huỳnh Ngọc Thuận — NOT changed here: a relay worker of kind "openai" can be created
    # without api_key. config._validate_relay only requires secrets.api_key for Anthropic and for
    # RunPod pods, so an OpenAI relay without a key passes validation. Whether that is intentional
    # (a key added later / a keyless local endpoint) or a missing check is still open; deciding it
    # is Thuận's call, so this code keeps the current behaviour and only records the question.
    provider = {"id": wid, "adapter": "relay", "enabled": True, "owner": "self", "model": names[0],
                "models": names[1:], "capabilities": ["coding"],
                "quota": {"gpu_seconds": 0, "concurrency": concurrency}, "secrets": secrets, "relay": relay}
    label = _display_label(body)
    if label is not None:
        provider["label"] = label
    return provider, files, report


def add_worker(config_path: Path, body: dict, sealer=None) -> dict:
    raw = _load(config_path)
    secrets_dir = config_path.parent / "secrets"
    pre_minted = None
    if body.get("type") == "kaggle" and body.get("worker_token"):
        if not isinstance(body["worker_token"], str):
            raise ConfigError("worker_token phải là chuỗi")
        pre_minted = str(body["worker_token"])
        # The mint stays pending until the write below succeeds, so a refused create
        # (bad kernel, duplicate id, ...) can be retried with the same token.
        if not has_pending_kaggle_token(config_path.parent, pre_minted):
            raise ConfigError("token Kaggle chưa được cấp ở Bước 1 hoặc đã dùng rồi: "
                              "mở lại Bước 1 để lấy token mới")
    provider, files, report = build_provider(body, raw, secrets_dir, pre_minted_token=pre_minted)
    raw["providers"] = [*(raw.get("providers") or []), provider]
    validate_config(raw)                       # before any key is written: a typo costs nothing
    for path, value in files.items():
        write_secret(path, value, sealer=sealer)
    report["backup"] = str(_save(config_path, raw))
    if pre_minted is not None:
        consume_pending_kaggle_token(config_path.parent, pre_minted)
    report["restart_needed"] = True
    return report


EDITABLE = {"enabled", "price_in", "price_out", "price_cached", "price_hour", "daily_cap", "monthly_cap", "idle_minutes",
            "concurrency", "via", "kernel", "base_url", "models", "label", "gpu_hours", *SECRET_FIELDS}


def _gpu_seconds(value: Any) -> int:
    """Trần quota GPU chủ nhập (giờ) → giây lưu trong quota.gpu_seconds."""
    import math

    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ConfigError("trần quota GPU cần số giờ")
    try:
        hours = float(value)
    except (TypeError, ValueError):
        raise ConfigError("trần quota GPU cần số giờ") from None
    if not math.isfinite(hours) or not math.isfinite(hours * 3600):
        raise ConfigError("trần quota GPU phải là số giờ hữu hạn")
    if hours < 0:
        raise ConfigError("trần quota GPU không được âm")
    return int(hours * 3600)


def update_worker(config_path: Path, worker_id: str, changes: dict, sealer=None) -> dict:
    unknown = set(changes) - EDITABLE
    if unknown:
        raise ConfigError(f"không sửa được: {', '.join(sorted(unknown))}")
    raw = _load(config_path)
    provider = next((p for p in raw.get("providers") or [] if worker_id in (p.get("id"), p.get("worker_id"))), None)
    if provider is None or provider.get("adapter") not in ("pull", "relay"):
        raise ConfigError(f"không có worker {worker_id}")
    secrets_dir = config_path.parent / "secrets"
    files: dict[Path, str] = {}
    relay, launch = provider.get("relay") or {}, provider.get("launch")
    pod = relay.get("pod") if relay else None
    for key, value in changes.items():
        if key in SECRET_FIELDS and (value is None or value == ""):
            continue  # an empty secret field means "keep the stored key"
        if _is_muse_provider(provider):
            # A Muse worker's address is the local CLIProxyAPI sidecar, fixed; its price is
            # 0 (subscription) and its key is Kite's sidecar key — none of them is editable
            # here. Label, models and the other generic fields stay editable below.
            if key in ("base_url", "price_in", "price_out", "price_cached", "api_key"):
                raise ConfigError(f"worker Muse dùng sidecar CLIProxyAPI {MUSE_BASE_URL}: "
                                  f"không sửa được {key} ở đây")
            if key == "models":
                names = _muse_models({"models": value})
                provider["model"], provider["models"] = names[0], names[1:]
                continue
        if key == "enabled":
            if not isinstance(value, bool):
                raise ConfigError("enabled phải là true hoặc false")
            provider["enabled"] = value
        elif key == "concurrency":
            provider.setdefault("quota", {})["concurrency"] = _int_field(value, "concurrency")
        elif key == "models":
            names, upstream = _models(value)
            provider["model"], provider["models"] = names[0], names[1:]
            if relay is not None and provider.get("adapter") == "relay":
                relay["upstream"] = upstream
        elif key in ("price_in", "price_out") and relay and not pod:
            relay.setdefault("price", {})["input" if key == "price_in" else "output"] = _float_field(value or 0, key)
        elif key == "price_cached" and relay and not pod:
            if value is None or value == "":
                relay.setdefault("price", {}).pop("cached", None)
            else:
                relay.setdefault("price", {})["cached"] = _float_field(value, key)
        elif key in ("daily_cap", "monthly_cap") and relay:
            caps = relay.setdefault("caps", {})
            name = "daily_usd" if key == "daily_cap" else "monthly_usd"
            if value is None or (isinstance(value, str) and not value.strip()):
                caps.pop(name, None)
            else:
                caps[name] = _float_field(value, key)
        elif key == "price_hour" and pod is not None:
            if value is None:
                pod.pop("price_hour", None)
            else:
                pod["price_hour"] = _float_field(value, key)
        elif key == "idle_minutes" and (pod is not None or launch):
            (pod if pod is not None else launch)["idle_minutes"] = _int_field(value, "idle_minutes")
        elif key == "gpu_hours" and provider.get("adapter") == "pull":
            provider.setdefault("quota", {})["gpu_seconds"] = _gpu_seconds(value)
        elif key in ("via", "kernel") and launch:
            launch[key] = value
        elif key == "base_url" and relay:
            if pod is not None:
                derived = f"https://{pod.get('id')}-{pod.get('port', 8000)}.proxy.runpod.net/v1"
                if str(value).strip().rstrip("/") != derived:
                    raise ConfigError("worker RunPod dùng địa chỉ proxy suy ra từ pod id và cổng "
                                      f"({derived}): không đặt base_url riêng")
                relay.pop("base_url", None)  # the derived address stands; store no copy
            else:
                relay["base_url"] = str(value).strip()
        elif key == "label":
            if not isinstance(value, str):
                raise ConfigError("label phải là chuỗi")
            if value.strip():
                provider["label"] = value.strip()
            else:
                provider.pop("label", None)
        elif key in SECRET_FIELDS and value:
            # A secret of another worker kind is refused, never stored on
            # this worker (A5: cross-type PATCH used to write the file).
            if (key == "api_key" and provider.get("adapter") != "relay") \
                    or (key == "runpod_api_key" and pod is None) \
                    or (key == "kaggle_api_token" and provider.get("adapter") != "pull"):
                raise ConfigError(f"{key} không áp dụng cho worker {worker_id}")
            name = {"api_key": "api_key", "runpod_api_key": "runpod_api_key",
                    "kaggle_api_token": "kaggle_api_token"}[key]
            path = secrets_dir / f"{name}_{worker_id}"
            files[path] = _secret_value(value, key)
            provider.setdefault("secrets", {})[name] = f"file:{path}"
        else:
            raise ConfigError(f"{key} không áp dụng cho worker {worker_id}")
    validate_config(raw)
    for path, value in files.items():
        write_secret(path, value, sealer=sealer)
    backup = _save(config_path, raw)
    return {"updated": worker_id, "fields": sorted(changes), "backup": str(backup), "restart_needed": True}


def remove_worker(config_path: Path, worker_id: str) -> dict:
    raw = _load(config_path)
    providers = raw.get("providers") or []
    provider = next((p for p in providers if worker_id in (p.get("id"), p.get("worker_id"))), None)
    if provider is None or provider.get("adapter") not in ("pull", "relay"):
        raise ConfigError(f"không có worker {worker_id}")
    raw["providers"] = [p for p in providers if p is not provider]
    backup = _save(config_path, raw)
    secrets_dir = (config_path.parent / "secrets").resolve()
    # Files another worker still references (compared by resolved path, so a
    # hand-edited second reference to the same file also counts as shared).
    still_referenced = {Path(str(ref)[5:]).resolve()
                        for p in raw["providers"] for ref in (p.get("secrets") or {}).values()
                        if str(ref).startswith("file:")}
    removed = []
    for reference in (provider.get("secrets") or {}).values():
        path = Path(str(reference)[5:]).resolve() if str(reference).startswith("file:") else None
        # Only Kite's own key files in the secrets folder: this worker's, or
        # an orphaned key file no worker references any more (a shared ref
        # hand-edited onto another worker — A5). web_key matches no key
        # prefix, so it can never be removed here.
        if path is not None and path.parent == secrets_dir and path not in still_referenced \
                and (path.name.endswith(f"_{worker_id}")
                     or path.name.startswith(("api_key_", "runpod_api_key_",
                                              "kaggle_api_token_", "worker_token_"))) \
                and path.name not in removed:
            path.unlink(missing_ok=True)
            removed.append(path.name)
    return {"removed": worker_id, "secret_files_removed": removed, "backup": str(backup), "restart_needed": True}


# ---------------------------------------------------------------- connection tests (nothing is saved)
def _header_secrets(headers: dict) -> list[str]:
    """The credential values a probe presented (Bearer token, x-api-key)."""
    secrets: list[str] = []
    authorization = str(headers.get("Authorization") or "")
    if authorization.startswith("Bearer ") and authorization[7:].strip():
        secrets.append(authorization[7:].strip())
    api_key = str(headers.get("x-api-key") or "").strip()
    if api_key:
        secrets.append(api_key)
    return secrets


def _has_control_chars(value: str) -> bool:
    """True when ``value`` carries a C0/DEL control character (newline, CR,
    ...). Such a value can never ride an HTTP header: aiohttp raises
    ValueError ("Forbidden control character detected in headers") — not a
    ClientError — so a key pasted with a stray newline must be refused
    here with the real reason instead of escaping the probe as a 500."""
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _url_has_userinfo(base: str) -> bool:
    """True when the URL carries a username/password: credentials inside an
    address leak wherever the address is shown (worker rows, probe details)
    and aiohttp would also send them as Basic auth — keys ride the api_key
    field and its secret file, never the URL (A5)."""
    try:
        parts = urlparse(base)
    except ValueError:
        return False
    return bool(parts.username or parts.password)


def _redact(text: str, secrets: Any) -> str:
    """``text`` with every presented credential replaced by ``***``: an
    upstream error body is untrusted and must not echo the key back into
    the probe answer."""
    redacted = str(text)
    for secret in secrets or ():
        if secret:
            redacted = redacted.replace(str(secret), "***")
    return redacted


async def _muse_test_connection(body: dict, factory, timeout) -> dict:
    """Probe the local CLIProxyAPI sidecar for a Muse (Meta) worker.

    The sidecar has distinct states and each needs its own next step, so the
    answer names the state instead of one generic "không kết nối được"
    (tests: ``test_workers_muse.py`` V3-8 block):

    - no key in the body: no Meta login has minted one yet — the key is
      minted by Kite at the first Meta login through the sidecar
      (``muse_sidecar.SidecarManager._ensure_login_prerequisites``) and the
      form adopts it from GET .../muse/sidecar/key; nothing is called.
    - unreachable / timeout: the sidecar is not running (or not answering).
    - HTTP 401: the key is wrong — the sidecar refuses it.
    - 200 but no Muse model listed: not logged in to Meta yet (the live
      sidecar answers ``200 {"data":[]}`` before any login, checked
      2026-12-02 — see ``muse_sidecar.check_login``); no chat call is made.
    - 200 with a Muse model listed, but the typed model is not among them:
      listing, key and login are all right, so ``ok`` stays True (the
      ``_chat_probe`` contract) with ``model_ok=False``; no chat call is
      made for a model the sidecar does not list.
    - the typed (or first listed Muse) model is listed: one chat token,
      exactly like the other brands (``_chat_probe``).

    Other brands keep their old contract in :func:`test_connection`.
    """
    import aiohttp

    api_key = str(body.get("api_key") or "").strip()
    if not api_key:
        return {"ok": False,
                "detail": "chưa có khóa sidecar (khóa do Kite sinh khi đăng nhập Meta lần đầu "
                          "qua sidecar) — đăng nhập Meta ở hộp hướng dẫn trước khi thử kết nối; "
                          "đã đăng nhập rồi thì mở lại form để đọc khóa mới"}
    if _has_control_chars(api_key):
        return {"ok": False,
                "detail": "khóa sidecar chứa ký tự điều khiển (vd xuống dòng) nên không gửi "
                          "được — dán lại khóa không kèm ký tự lạ rồi thử lại"}
    base = str(body.get("base_url") or "").strip().rstrip("/") or MUSE_BASE_URL
    if not base.startswith(("https://", "http://")):
        return {"ok": False, "detail": "cần base URL dạng https://..."}
    import ipaddress
    from urllib.parse import urlparse

    host = urlparse(base).hostname or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        # The sidecar lives on this machine (create pins MUSE_BASE_URL): the
        # probe follows the form's address only while it stays loopback, so
        # the sidecar key never leaves this machine for a foreign host.
        return {"ok": False,
                "detail": f"worker Muse dùng sidecar CLIProxyAPI {MUSE_BASE_URL}: "
                          "địa chỉ gateway phải là địa chỉ sidecar trên máy này"}
    if _url_has_userinfo(base):
        return {"ok": False,
                "detail": "base URL không được chứa tên đăng nhập/mật khẩu trong địa chỉ "
                          "— khóa API gửi ở ô khóa riêng"}
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with factory() as session:
            async with session.get(base + "/models", headers=headers, timeout=timeout) as response:
                text = await response.text()
                status = response.status
            if status == 401:
                return {"ok": False,
                        "detail": "key sai: sidecar từ chối khóa — khóa không khớp cấu hình "
                                  "sidecar (HTTP 401)"}
            if status != 200:
                return {"ok": False,
                        "detail": f"sidecar trả HTTP {status}: {_redact(text, [api_key])[:200]}"}
            try:
                data = json.loads(text) if text.strip() else {}
            except json.JSONDecodeError:
                data = None
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                return {"ok": False, "models": [],
                        "detail": "sidecar trả dữ liệu không đọc được — chưa xác nhận được "
                                  "đăng nhập Meta"}
            models = [m["id"] for m in rows
                      if isinstance(m, dict) and isinstance(m.get("id"), str)
                      and api_key not in m["id"]][:50]
            muse_listed = [m for m in models if m in MUSE_MODELS]
            if not muse_listed:
                return {"ok": False, "models": models,
                        "detail": "chưa đăng nhập Meta: sidecar không liệt kê model Muse nào "
                                  f"({', '.join(MUSE_MODELS)}) — đăng nhập Meta ở hộp hướng "
                                  "dẫn rồi thử lại"}
            result = {"ok": True, "detail": f"kết nối được; {len(models)} model", "models": models}
            model = _typed_model(body) or muse_listed[0]
            if model not in models:
                result.update(
                    model_tested=model, model_ok=False, model_verdict="unusable",
                    chat_detail=f"model {model} không có trong danh sách sidecar liệt kê "
                                f"({', '.join(muse_listed)}) — chọn model sidecar đang liệt kê")
                return result
            result.update(await _chat_probe(session, "muse", base, headers, model, timeout))
            return result
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        # ValueError: aiohttp's header/URL validation (a control character
        # in a header value, a malformed URL) — an answer, never a 500.
        return {"ok": False,
                "detail": f"sidecar chưa chạy hoặc không trả lời: không nối được sidecar "
                          f"CLIProxyAPI ở {base} ({type(exc).__name__}) — khởi động sidecar "
                          "rồi thử lại"}


async def test_connection(body: dict, *, session_factory=None, runner=None) -> dict:
    """Try the key and address the owner typed: list the API's models, read the pod, or ask Kaggle."""
    import aiohttp

    kind = body.get("type")
    if body.get("models") is not None and not isinstance(body["models"], list):
        return {"ok": False, "detail": "models phải là danh sách tên model"}
    if isinstance(body.get("models"), list) and any(not isinstance(m, str) for m in body["models"]):
        return {"ok": False, "detail": "models phải là danh sách tên model (mỗi model là một chuỗi)"}
    factory = session_factory or aiohttp.ClientSession
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        if kind == "muse":
            # Muse is probed at the local CLIProxyAPI sidecar with its own
            # state table (sidecar down / not logged in / wrong key / model
            # missing): see _muse_test_connection. The form sends the
            # gateway address, key and model it holds, so the probe uses
            # exactly those (the address defaults to the sidecar's).
            return await _muse_test_connection(body, factory, timeout)
        if kind in ("openai", "anthropic"):
            base = str(body.get("base_url") or ("https://api.anthropic.com" if kind == "anthropic" else "")).strip().rstrip("/")
            while kind == "anthropic" and base.endswith("/v1"):
                base = base[:-3]  # the probe appends /v1/... itself, like the relay
            if not base.startswith(("https://", "http://")):
                return {"ok": False, "detail": "cần base URL dạng https://..."}
            if _url_has_userinfo(base):
                return {"ok": False,
                        "detail": "base URL không được chứa tên đăng nhập/mật khẩu trong địa chỉ "
                                  "— khóa API gửi ở ô khóa riêng"}
            typed_key = str(body.get("api_key") or "").strip()
            if _has_control_chars(typed_key):
                return {"ok": False,
                        "detail": "khóa API chứa ký tự điều khiển (vd xuống dòng) nên không gửi "
                                  "được — dán lại khóa không kèm ký tự lạ rồi thử lại"}
            headers = ({"x-api-key": typed_key, "anthropic-version": ANTHROPIC_VERSION}
                       if kind == "anthropic" else
                       ({"Authorization": f"Bearer {typed_key}"} if typed_key else {}))
            url = base + ("/v1/models" if kind == "anthropic" else "/models")
            async with factory() as session:
                async with session.get(url, headers=headers, timeout=timeout) as response:
                    text = await response.text()
                    if response.status != 200:
                        return {"ok": False,
                                "detail": f"HTTP {response.status}: "
                                          f"{_redact(text, _header_secrets(headers))[:200]}"}
                try:
                    data = json.loads(text) if text.strip() else {}
                except json.JSONDecodeError:
                    data = None
                if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                    return {"ok": False, "models": [],
                            "detail": "API trả dữ liệu không đọc được — chưa xác nhận được danh sách model"}
                presented = _header_secrets(headers)
                models = [m["id"] for m in data["data"]
                          if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
                          and not any(s in m["id"] for s in presented)][:50]
                result = {"ok": True, "detail": f"kết nối được; {len(models)} model", "models": models}
                typed = _typed_model(body)
                model = typed or (models[0] if models else None)
                if typed and typed not in models and len(models) < 50:
                    # The listing succeeded and was not cut at the 50 cap, so
                    # the typed model is certainly not one the vendor serves:
                    # unusable, and no chat probe is spent proving it. At the
                    # cap the model may sit beyond the cut, so the probe
                    # still decides (model_verdict, Thuận 05/12/2026).
                    result.update(
                        model_tested=typed, model_ok=False, model_verdict="unusable",
                        chat_detail=f"model {typed} không có trong danh sách hãng liệt kê "
                                    f"({len(models)} model) — chọn model hãng đang liệt kê "
                                    "hoặc kiểm tra lại tên model đã gõ")
                elif model:
                    result.update(await _chat_probe(session, kind, base, headers, model, timeout))
                return result
        if kind == "runpod":
            from ..pods import PodError, RunPodClient

            rp_key = str(body.get("runpod_api_key") or "").strip()
            pod_id = str(body.get("pod_id") or "").strip()
            if not rp_key or not pod_id:
                return {"ok": False, "detail": "cần RunPod API key và pod id để thử kết nối"}
            if _has_control_chars(rp_key):
                return {"ok": False,
                        "detail": "RunPod API key chứa ký tự điều khiển (vd xuống dòng) nên không "
                                  "gửi được — dán lại khóa không kèm ký tự lạ rồi thử lại"}
            if any(char.isspace() or char == "/" or ord(char) < 32 or ord(char) == 127
                   for char in pod_id):
                return {"ok": False,
                        "detail": "pod id không hợp lệ: pod id là mã pod trong RunPod console, "
                                  "không chứa khoảng trắng hay '/'"}
            try:
                pod = await RunPodClient(rp_key, session_factory=session_factory).get(pod_id)
            except PodError as exc:
                return {"ok": False, "detail": str(exc)}
            return {"ok": True, "detail": f"pod {pod.get('id')} đang {pod.get('status')}", "status": pod.get("status"),
                    "price_hour": pod.get("cost")}
        if kind == "kaggle":
            return await asyncio.to_thread(_kaggle_test, body, runner)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        # ValueError: aiohttp's header/URL validation — an answer, never a 500.
        return {"ok": False, "detail": f"không kết nối được ({type(exc).__name__})"}
    return {"ok": False, "detail": f"không thử được loại {kind}"}


def _typed_model(body: dict) -> str | None:
    """The first model the owner typed in the form ('name' or 'name=the-api's-own-id'): the id the API
    itself knows is the one a test call has to use."""
    models = body.get("models")
    for item in models if isinstance(models, (list, tuple)) else []:
        name, _, target = str(item).partition("=")
        if name.strip():
            return (target or name).strip()
    return None


async def _chat_probe(session, kind: str, base: str, headers: dict, model: str, timeout) -> dict:
    """One smallest-possible chat call against a listed API: proves the model itself answers (not only
    that the key lists models), times it, and notes whether the API reports token usage — without a
    usage figure Kite can only estimate what every later call costs. A failed probe never undoes the
    successful listing: the caller still gets ok=True with model_ok=False and the reason in chat_detail.

    ``model_verdict`` separates what the probe actually proved (Thuận
    05/12/2026): "ok" when the model answered; "unusable" only when the
    vendor refused the model itself (HTTP 400/404 whose error body names
    the model — model_not_found, invalid model, a not_found_error about
    the model); "inconclusive" for everything else (timeout, network,
    5xx, 429, 401/403, a 4xx that never mentions the model): those say
    nothing about whether the model would work on a retry."""
    import aiohttp

    if kind == "anthropic":
        url, payload = base + "/v1/messages", {"model": model, "max_tokens": 1,
                                               "messages": [{"role": "user", "content": "ping"}]}
    else:
        url, payload = base + "/chat/completions", {"model": model, "max_tokens": 1,
                                                    "messages": [{"role": "user", "content": "ping"}]}
    probe: dict[str, Any] = {"model_tested": model}
    started = time.monotonic()
    try:
        async with session.post(url, headers=headers, json=payload, timeout=timeout) as response:
            text = await response.text()
            probe["latency_ms"] = round((time.monotonic() - started) * 1000)
            if response.status != 200:
                # 400/404 naming the model is the vendor refusing the model
                # itself; any other refusal (auth, rate limit, 5xx, a 4xx
                # about something else) proves nothing about the model.
                verdict = ("unusable" if response.status in (400, 404)
                           and "model" in text.lower() else "inconclusive")
                probe.update(model_ok=False, model_verdict=verdict,
                             chat_detail=f"HTTP {response.status}: "
                                         f"{_redact(text, _header_secrets(headers))[:200]}")
                return probe
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        probe["latency_ms"] = round((time.monotonic() - started) * 1000)
        probe.update(model_ok=False, model_verdict="inconclusive",
                     chat_detail=f"không gọi được ({type(exc).__name__})")
        return probe
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        data = {}
    usage = data.get("usage") if isinstance(data, dict) else None
    probe["model_ok"] = True
    probe["model_verdict"] = "ok"
    probe["usage_reported"] = isinstance(usage, dict) and bool(usage)
    return probe


def _kaggle_test(body: dict, runner=None) -> dict:
    from ..launcher import kaggle_command, parse_status

    kernel, token = str(body.get("kernel") or "").strip(), str(body.get("kaggle_api_token") or "").strip()
    if not kernel or not token:
        return {"ok": False, "detail": "cần notebook (<user>/<slug>) và Kaggle API token"}
    if _has_control_chars(kernel) or _has_control_chars(token):
        return {"ok": False, "detail": "kernel hoặc Kaggle API token chứa ký tự điều khiển "
                                       "(vd xuống dòng) — dán lại không kèm ký tự lạ"}
    parts = kernel.split("/")
    if len(parts) != 2 or not all(parts) or any(char.isspace() for char in kernel):
        return {"ok": False, "detail": "kernel phải dạng <user>/<slug> như trong URL notebook Kaggle"}
    with tempfile.TemporaryDirectory(prefix="kite-kaggle-") as folder:
        token_file = Path(folder) / "token"
        write_secret(token_file, token)
        env = {k: v for k, v in os.environ.items() if not k.startswith("KAGGLE_")}
        env.update(KAGGLE_CONFIG_DIR=folder, KAGGLE_API_TOKEN=str(token_file))
        command = [kaggle_command(), "kernels", "status", kernel]
        if runner is not None:
            code, output = runner(command, env, 60)
        else:
            try:
                done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
                code, output = done.returncode, (done.stdout or "") + (done.stderr or "")
            except (OSError, subprocess.TimeoutExpired) as exc:
                return {"ok": False, "detail": f"không chạy được Kaggle CLI: {_redact(str(exc), [token])}"}
    status = parse_status(output) if code == 0 else None
    if status is None:
        # CLI output is untrusted text: it must not echo the Kaggle token back.
        # Keep the headline (the CLI puts its verdict first — e.g.
        # "Authentication required to call the Kaggle API."), not the tail:
        # the tail of an auth refusal is generic setup guidance that reads
        # as gibberish without the headline (Pha 3 Việc 2-B, ca 3f).
        cleaned = _redact(output.strip(), [token])
        if re.search(r"Authentication required|Unauthorized|\b401\b|invalid.{0,30}token|credentials",
                     cleaned, re.IGNORECASE):
            return {"ok": False,
                    "detail": "Kaggle từ chối xác thực: Kaggle API token không hợp lệ hoặc đã hết hạn "
                              "(kaggle.com/settings → API). " + cleaned[:120]}
        return {"ok": False, "detail": "Kaggle không trả lời: " + cleaned[:200]}
    return {"ok": True, "detail": f"notebook {kernel}: lần chạy gần nhất {status}", "status": status}
