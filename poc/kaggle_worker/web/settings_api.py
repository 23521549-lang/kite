"""HTTP API for the Settings page — the parts the page still misses.

Mounted by the agent trưởng into ``create_app`` (``web/app.py``) as::

    from .settings_api import create_router as create_settings_router
    app.include_router(create_settings_router(ctx, auth, audit))

``ctx`` is the ``WebContext`` of ``app.py``; ``auth`` is its ``auth(request)``
closure (raises 401/403, enforces the session + CSRF); ``audit`` is its
``audit(session, action, target, ok, detail)`` closure. Mount BEFORE the
``/{path:path}`` catch-all below, like the other ``/api/*`` routers.

What already exists elsewhere — reused, NOT re-implemented here:

- change password: ``POST /api/auth/password`` (``web/app.py`` — old password +
  new password + current 2FA code, argon2, other sessions closed);
- TOTP on: ``POST /api/auth/totp/begin`` + ``POST /api/auth/totp/confirm``
  (``web/app.py`` — the confirm response issues the recovery codes);
- ntfy test: ``POST /api/settings/ntfy/test`` (``web/app.py``);
- restart: ``POST /api/system/restart`` (``web/app.py`` — 409 while a task
  runs unless ``force``, only ``kite-gateway`` / ``kite-workflow-worker``);
- machine summary: ``GET /api/settings`` (``web/app.py``).

What this router adds (all under ``/api/settings/``):

- ``GET /api/settings/security`` — TOTP on/off, whether an authenticator-app
  change is waiting for confirmation (``totp_rotation_pending``, a bare bool
  so the page can restore the waiting block after a reload — the pending
  key itself is never returned), and how many recovery codes are still
  unused (a count only; the codes themselves are never listed again).
- ``POST /api/settings/recovery-codes`` — a fresh set of 10 recovery codes,
  shown exactly once; only their digests are stored (``security.py``).
  Needs a fresh password + current 2FA code, with the same failure counter
  and lock as signing in (``web/app.py: check_second_factor``).

  Recovery-code count — unified at 10 on both paths (Thuận's decision
  02/12, locked by test): this endpoint and the first TOTP confirmation
  (``POST /api/auth/totp/confirm`` in ``app.py``, and
  ``settings_store.confirm_totp_rotation``) both issue
  ``security.RECOVERY_COUNT = 10`` codes; ``RECOVERY_CODE_COUNT`` below is
  that same constant, not a second number. The front end must still render
  however many codes the API actually returns (``len(recovery_codes)`` /
  ``count``) and must NOT hard-code the count. This endpoint issues its set
  through ``settings_store.regenerate_recovery_codes`` (the one shared
  issue path, which also revokes the sessions the retired set may have
  opened — every session except the caller's, like a password change);
  the failure counter / lock around re-authentication likewise comes from
  the store (``register_failure`` / ``clear_failures``).
- ``GET`` / ``PUT /api/settings/notifications`` — ntfy on/off + topic URL +
  near-cap threshold, through ``settings_store.set_notify`` (validated,
  backed up, atomic) and ``notify_status`` for the read. The URL is written
  to the same 0600 secret file ``kite notify setup`` uses (``secrets/ntfy_url``,
  sealed under the web key by ``workers.write_secret``); it is NEVER returned
  to the client or logged.
  Enabling (or saving only ``near_cap_pct``) without a URL re-uses the
  stored secret file when one exists; only a first-time enable with no
  stored URL is a 400. Disabling only removes the ntfy URL reference —
  the store keeps ``near_cap_pct`` (unlike ``kite notify off``, which
  drops the whole ``notify`` section); the secret file stays.
- ``GET /api/settings/backup`` — the config as JSON, redacted by
  ``config.redact_config`` (secret values never resolved, never sent).
- ``GET`` / ``PUT /api/settings/limits`` — per-worker daily/monthly USD caps
  (relay workers only) and the Kaggle GPU quota in hours (workers with a
  launch only), read through ``settings_store.limits_view`` and written
  through ``settings_store.set_limits`` (one validated, backed-up save per
  worker). The gateway reads the config at start, so a new cap/quota
  applies after a gateway restart (``POST /api/system/restart``).

  The same endpoints also carry the **system-wide** limits block (demo
  "Giới hạn & Chi phí", gap-table §10.9 / P0-5, option (a) — keep the
  per-worker editor AND add the system-wide block above it):

  - ``system`` — ``{daily_usd, monthly_usd, kaggle_quota_hours, warn_pct}``
    (``null`` = no system cap; ``warn_pct`` defaults to 80, the same
    default as ``notify.near_cap_pct``). It lives in its own file,
    ``settings-limits.json`` next to ``config.yaml`` — NOT in ``config.yaml``,
    because ``config.py`` has no system-limits field and this router owns
    neither ``config.py`` nor ``settings_store.py``; a new top-level config
    key would be silently dropped by any writer that round-trips the
    validated schema. Writes are atomic (temp file + ``os.replace``, 0600)
    and keep the previous version as ``settings-limits.json.bak``.
    Re-saving identical values does not rewrite the file. A corrupt file
    reads back as the defaults with ``system.corrupt == true`` (the page
    keeps working); saving repairs it.
  - ``progress`` — the two bars the front end draws, computed live from the
    same sources the Monitor/Overview pages use: month spend is the sum of
    ``SpendLedger.spent(worker)[1]`` over relay workers (UTC month, the
    same total ``GET /api/overview`` reports as ``spend_month_usd``);
    Kaggle use is the sum of journal ``gateway`` ``run_s`` over pull
    workers with a launch in the last 7 days (the same rule as
    ``monitor_store.kaggle_usage``). The read computation lives in
    ``web/system_limits.py`` (shared with the monitor-page payload, which
    folds the same ``system`` + ``progress`` blocks in); the import
    contracts forbid this router importing another page's store, and the
    shared helper keeps both surfaces on one computation. Either figure
    is ``null`` when its source cannot be read; a percentage is ``null``
    when its cap is unset. ``at_warn`` is
    true when either percentage reaches ``warn_pct`` (or the month cap is
    0 while anything was spent).

  Deliberate non-goal, stated so nobody over-claims it: the gateway does
  NOT enforce the system-wide caps yet — ``SpendLedger`` enforces the
  per-worker caps only. The system block is stored, returned and drawn;
  gateway-side enforcement needs a gateway change in its own lane with its
  own approval. The ``note`` in the PUT response says so.

Deliberately NOT here — TOTP off. ``web/app.py: login`` verifies a TOTP code
against ``totp_secret`` unconditionally; clearing that secret would make
signing in fail (unsealing an empty value raises). Turning 2FA off needs a
login change in ``app.py`` first, which is outside this router's scope
(shared file, not to be touched by this lane).
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from ..config import ConfigError, redact_config
from . import security as sec
from . import settings_store as ss
from . import workers as wk
from .system_limits import (
    MAX_KAGGLE_QUOTA_HOURS,
    SYSTEM_LIMITS_DEFAULT,
    SYSTEM_LIMITS_FILE,
    load_system_limits,
    system_limits_path,
    system_limits_view,
    system_progress,
)

# Same limits as web/app.py (LOCK_AFTER / LOCK_SECONDS / IP_LIMIT / IP_WINDOW):
# 5 wrong re-authentication tries lock the account for 15 minutes; 20 wrong
# tries from one address in 15 minutes block that address. The try count
# itself lives in settings_store.register_failure (LOCK_AFTER); only the
# lock length is needed here, for the lockout audit detail.
_LOCK_SECONDS = 900
_IP_LIMIT, _IP_WINDOW = 20, 900

RECOVERY_CODE_COUNT = sec.RECOVERY_COUNT   # 10, shared with the first TOTP confirmation —
                                  # one constant for both paths (see module docstring);
                                  # the FE renders the count returned, never hard-codes it
_NTFY_SECRET_NAME = "ntfy_url"

# System-wide limits (gap-table §10.9 / P0-5, option (a)): the file next to
# config.yaml holding the whole-system caps + warning threshold. See the
# module docstring for why this is a side file, not a config.yaml key. The
# read side (load + progress) lives in ``web/system_limits.py`` so the
# monitor-page payload can fold the same blocks in without importing this
# router (import contracts C2/C3); the write side below stays here. The
# underscore names are kept as aliases — tests and the PUT handler use them.
_SYSTEM_LIMITS_DEFAULT = SYSTEM_LIMITS_DEFAULT
_system_limits_path = system_limits_path
_load_system_limits = load_system_limits
_system_progress = system_progress


def _field_names(names) -> str:
    """Unknown-field names for a 400 message. A name carrying a lone
    surrogate (legal in a JSON ``\\ud800`` escape, illegal in UTF-8) is
    shown with replacement characters — never as a raw codec error."""
    return ", ".join(name.encode("utf-8", "replace").decode("utf-8")
                     for name in sorted(names))


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(400, "body phải là JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "body phải là một object JSON")
    return body


def _number(body: dict, field: str) -> float | None:
    """A JSON number (null clears the value); anything else is a 400."""
    value = body[field]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise HTTPException(400, f"trường {field} phải là số")
    return float(value)


def _register_failure(ctx: Any, user: Any, ip: str, now: float) -> bool:
    """One more wrong re-authentication try; True when this try locks the account.

    The counter itself is ``settings_store.register_failure`` (the same rule
    as ``web/app.py: register_failure``: a lock that has already expired
    starts the count from zero). The lockout audit stays here, because the
    store does not audit.
    """
    locked = ss.register_failure(ctx.store, user, now=now)
    if locked:
        ctx.store.audit(user.username, ip, "lockout", user.username, False,
                        {"minutes": _LOCK_SECONDS // 60})
    return locked


def _reauth(ctx: Any, session: Any, audit: Callable[..., None], password: str, code: str) -> int:
    """Re-proving both factors for a sensitive account action.

    Mirrors ``web/app.py: check_second_factor`` (same IP limit, account failure
    counter and lock; success clears the counter). Returns the TOTP counter the
    code matched; the caller stores it as ``totp_last`` so the code is spent.
    """
    user = ctx.store.user(session.user.id)
    now, ip = ctx.clock(), session.ip
    if user is None:
        raise HTTPException(403, "mật khẩu hoặc mã 2FA không đúng")
    if ctx.store.failures_from(ip, _IP_WINDOW) >= _IP_LIMIT:
        audit(session, "reauth", ok=False, detail={"reason": "ip_limited"})
        raise HTTPException(429, "quá nhiều lần nhập sai từ địa chỉ này; thử lại sau 15 phút")
    if user.locked_until > now:
        raise HTTPException(429, f"tài khoản tạm khóa {round((user.locked_until - now) / 60) or 1} phút "
                                 "vì nhập sai nhiều lần")
    counter = sec.verify_totp(ctx.sealer.unseal(user.totp_secret), code, now=now,
                              last_counter=user.totp_last)
    password_ok = sec.verify_password(user.password_hash, password)
    if not password_ok or counter is None:
        ctx.store.attempt(ip, user.username, False)
        _register_failure(ctx, user, ip, now)
        audit(session, "reauth", ok=False)
        raise HTTPException(403, "mật khẩu hoặc mã 2FA không đúng")
    # Same stale-snapshot guard as web/app.py: check_second_factor — re-read
    # the lock after the slow password check, then claim the counter
    # atomically so one code cannot be spent twice across surfaces.
    fresh = ctx.store.user(user.id)
    if fresh is not None and fresh.locked_until > now:
        audit(session, "reauth", ok=False, detail={"reason": "locked"})
        raise HTTPException(429, f"tài khoản tạm khóa {round((fresh.locked_until - now) / 60) or 1} phút "
                                 "vì nhập sai nhiều lần")
    if not ctx.store.claim_totp_counter(user.id, counter):
        ctx.store.attempt(ip, user.username, False)
        _register_failure(ctx, user, ip, now)
        audit(session, "reauth", ok=False, detail={"reason": "code_replayed"})
        raise HTTPException(403, "mật khẩu hoặc mã 2FA không đúng")
    ctx.store.attempt(ip, user.username, True)
    ss.clear_failures(ctx.store, user.id)
    return counter


def _ntfy_secret_path(ctx: Any) -> Path:
    """The secret file holding the ntfy topic URL: the one ``notify.ntfy``
    already points at, or the file ``kite notify setup`` would create."""
    ref = ctx.config().notify.ntfy
    if isinstance(ref, str) and ref.startswith("file:"):
        return Path(ref[5:])
    return ctx.state_dir / "secrets" / _NTFY_SECRET_NAME


# ------------------------------------------------------------------ system-wide limits (write side; read side in system_limits.py)
def _save_system_limits(ctx: Any, limits: dict[str, Any]) -> Path | None:
    """Write the system-wide limits atomically (temp file + replace, 0600).

    The previous version, when one exists, is kept as
    ``settings-limits.json.bak``. Returns that backup path, or None on the
    first save. The caller skips the call when nothing changed, so a
    re-save of identical values leaves the file (and its backup) alone."""
    path = _system_limits_path(ctx)
    payload = json.dumps(limits, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    def write_atomic(target: Path, data: bytes) -> None:
        # Unique temp (mkstemp: O_EXCL, 0600 from birth): a planted
        # "<name>.tmp" symlink is never written through, and the temp
        # never lingers after a failed write.
        fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            os.replace(temp, target)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise

    try:
        old = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        write_atomic(path, payload.encode("utf-8"))
    except OSError:
        # A save that cannot land (the path is a directory, the disk is
        # full, permissions changed) is a 409 the page can show — never a
        # 500 — and the temp file never lingers.
        raise HTTPException(409, "không ghi được file giới hạn toàn hệ; "
                                 "kiểm tra thư mục dữ liệu rồi thử lại") from None
    if old is None:
        return None
    backup = path.with_name(path.name + ".bak")
    write_atomic(backup, old)
    return backup


def _snapshot_file(path: Path) -> bytes | None:
    """The bytes of a regular file, or None when there is no regular file
    to restore (missing, or a directory standing in its place)."""
    return path.read_bytes() if path.is_file() else None


def _restore_file(path: Path, snapshot: bytes | None) -> None:
    """Put a file back to its snapshot after a failed apply. A snapshot of
    None means "no file": remove a file the failed apply created, but
    never touch a directory that was already there. Best effort — the
    original failure is the one the caller reports."""
    try:
        if snapshot is not None:
            path.write_bytes(snapshot)
        elif path.is_file():
            path.unlink()
    except OSError:
        pass


def create_router(ctx: Any, auth: Callable[[Request], Any],
                  audit: Callable[..., None]) -> APIRouter:
    """Build the settings router. ``ctx`` / ``auth`` / ``audit`` are the
    ``WebContext`` and closures of ``web/app.py: create_app`` (see the module
    docstring); no other dependency is needed."""
    router = APIRouter()

    # ------------------------------------------------------------------ security status
    @router.get("/api/settings/security")
    async def security_status(request: Request):
        session = auth(request)
        user = ctx.store.user(session.user.id)
        if user is None:
            raise HTTPException(404, "không có tài khoản này")
        summary = ss.account_summary(ctx.store, user.id)
        # totp_rotation_pending is a bare bool (bool(totp_pending) in
        # account_summary): the page needs it to restore the "waiting for
        # the new app" block after a reload. The pending key is never
        # returned here — begin shows it exactly once.
        return {"totp_enabled": summary["totp_enabled"],
                "totp_rotation_pending": summary["totp_rotation_pending"],
                "recovery_codes_left": summary["recovery_codes_left"]}

    @router.post("/api/settings/recovery-codes")
    async def regenerate_recovery_codes(request: Request):
        session = auth(request)
        body = await _body(request)
        for field in ("password", "code"):
            if field not in body or not isinstance(body[field], str):
                raise HTTPException(400, f"thiếu trường {field}")
        counter = _reauth(ctx, session, audit, body["password"], body["code"])
        # Retiring the old set revokes the sessions it may have opened:
        # every session except this one is dropped (like a password
        # change). The count is measured around the call for the audit
        # record; the revocation itself is the store's single DELETE.
        sessions_before = len(ctx.store.list_sessions(session.user.id))
        try:
            codes = ss.regenerate_recovery_codes(ctx.store, session.user.id,
                                                 keep_session=getattr(session, "sid", None))
        except RuntimeError:
            audit(session, "recovery_codes_regenerated", ok=False,
                  detail={"reason": "generation_failed"})
            raise HTTPException(503, "không sinh được mã khôi phục; thử lại sau") from None
        dropped = sessions_before - len(ctx.store.list_sessions(session.user.id))
        ctx.store.update_user(session.user.id, totp_last=counter)
        audit(session, "recovery_codes_regenerated",
              detail={"count": len(codes), "other_sessions_closed": dropped})
        # The codes are returned exactly once and never logged or stored in
        # cleartext; dismissing them loses them for good.
        return {"ok": True, "recovery_codes": codes, "count": len(codes),
                "other_sessions_closed": dropped,
                "next": "lưu các mã khôi phục này ở nơi an toàn (chỉ hiện lần này): mỗi mã đăng nhập "
                        "thay mã 2FA được đúng một lần khi mất điện thoại"}

    # ------------------------------------------------------------------ notifications (ntfy)
    @router.get("/api/settings/notifications")
    async def notifications(request: Request):
        auth(request)
        return ss.notify_status(ctx.config())

    @router.put("/api/settings/notifications")
    async def update_notifications(request: Request):
        session = auth(request)
        body = await _body(request)
        unknown = set(body) - {"enabled", "url", "near_cap_pct"}
        if unknown:
            raise HTTPException(400, f"không sửa được trường: {_field_names(unknown)}")
        if "enabled" not in body or not isinstance(body["enabled"], bool):
            raise HTTPException(400, "thiếu trường enabled (true/false)")
        pct = None
        if "near_cap_pct" in body:
            pct = _number(body, "near_cap_pct")
            if pct is None or not 0 <= pct <= 100:
                raise HTTPException(400, "near_cap_pct phải nằm trong 0..100")
        url = body.get("url")
        if url is not None and not isinstance(url, str):
            raise HTTPException(400, "url phải là chuỗi")
        # A blank URL means "no URL given": re-use the stored secret file,
        # like before (the store would treat "" as a malformed URL).
        url_arg = url.strip() if isinstance(url, str) and url.strip() else None
        try:
            result = ss.set_notify(ctx.config_path, _ntfy_secret_path(ctx).parent,
                                   enabled=body["enabled"], url=url_arg,
                                   near_cap_pct=pct, sealer=ctx.sealer)
        except (ValueError, ConfigError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(409, "không lưu được cấu hình thông báo; thử lại sau") from exc
        if body["enabled"]:
            audit(session, "ntfy_enabled", detail={"near_cap_pct": result["near_cap_pct"]})
            return {"enabled": True, "near_cap_pct": result["near_cap_pct"],
                    "backup": result["backup"]}
        audit(session, "ntfy_disabled")
        return {"enabled": False, "backup": result["backup"]}

    # ------------------------------------------------------------------ backup
    @router.get("/api/settings/backup")
    async def backup(request: Request):
        auth(request)
        payload = redact_config(ctx.config())
        payload["notify"] = {"configured": bool(ctx.config().notify.ntfy),
                             "near_cap_pct": ctx.config().notify.near_cap_pct}
        return JSONResponse(content=payload, headers={
            "Content-Disposition": 'attachment; filename="kite-config-redacted.json"'})

    # ------------------------------------------------------------------ limits and cost
    @router.get("/api/settings/limits")
    async def limits(request: Request):
        auth(request)
        config = ctx.config()
        view = ss.limits_view(config)
        rows = []
        for provider in config.providers:
            caps = view["relay_caps"].get(provider.effective_worker_id, {})
            rows.append({"id": provider.id, "adapter": provider.adapter,
                         "label": provider.label,
                         "relay": provider.relay is not None,
                         "kaggle": provider.launch is not None,
                         "daily_usd": caps.get("daily_usd"),
                         "monthly_usd": caps.get("monthly_usd"),
                         "kaggle_quota_hours": view["kaggle_quota_hours"].get(
                             provider.effective_worker_id)})
        # system + progress: the shared read view (system_limits.py) — the
        # monitor-page payload folds exactly this in, so both surfaces
        # always report the same caps and percentages.
        return {"providers": rows, **system_limits_view(ctx, config)}

    @router.put("/api/settings/limits")
    async def update_limits(request: Request):
        session = auth(request)
        body = await _body(request)
        unknown_top = set(body) - {"providers", "system"}
        if unknown_top:
            raise HTTPException(400, f"không sửa được trường: {_field_names(unknown_top)}")
        entries = body.get("providers")
        if entries is not None and not isinstance(entries, list):
            raise HTTPException(400, "providers phải là danh sách worker cần sửa")
        system_patch = body.get("system")
        if system_patch is not None and not isinstance(system_patch, dict):
            raise HTTPException(400, "system phải là một object JSON")
        has_providers = isinstance(entries, list) and len(entries) > 0
        if not has_providers and system_patch is None:
            raise HTTPException(400, "cần providers (ít nhất 1 worker) hoặc system để sửa")
        known = {p.id: p for p in ctx.config().providers}
        updates: list[dict[str, Any]] = []
        for entry in entries or []:
            if not isinstance(entry, dict):
                raise HTTPException(400, "mỗi worker phải là một object JSON")
            unknown = set(entry) - {"id", "daily_usd", "monthly_usd", "kaggle_quota_hours"}
            if unknown:
                raise HTTPException(400, f"không sửa được trường: {_field_names(unknown)}")
            provider_id = entry.get("id")
            if not isinstance(provider_id, str) or provider_id not in known:
                raise HTTPException(400, f"không có worker {provider_id!r}")
            provider = known[provider_id]
            change: dict[str, Any] = {"id": provider_id}
            if "daily_usd" in entry or "monthly_usd" in entry:
                if provider.relay is None:
                    raise HTTPException(400, f"worker {provider_id} không phải relay trả tiền nên "
                                              "không có trần USD ngày/tháng")
                for field in ("daily_usd", "monthly_usd"):
                    if field in entry:
                        value = _number(entry, field)
                        if value is not None and value < 0:
                            raise HTTPException(400, f"trường {field} không được âm")
                        change[field] = value
            if "kaggle_quota_hours" in entry:
                if provider.launch is None:
                    raise HTTPException(400, f"worker {provider_id} không chạy trên Kaggle nên "
                                              "không có trần quota GPU giờ")
                hours = _number(entry, "kaggle_quota_hours")
                if hours is None or not 0 < hours <= MAX_KAGGLE_QUOTA_HOURS:
                    raise HTTPException(400, "kaggle_quota_hours phải nằm trong 0..168 giờ")
                change["kaggle_quota_hours"] = hours
            updates.append(change)
        # Validate the system-wide patch before writing anything, so a bad
        # system block never leaves half-applied per-worker caps behind.
        # Only the fields present change (merge); null clears a cap, null
        # warn_pct resets it to the 80% default.
        current_system: dict[str, Any] | None = None
        system_new: dict[str, Any] | None = None
        if system_patch is not None:
            unknown = set(system_patch) - {"daily_usd", "monthly_usd", "kaggle_quota_hours",
                                           "warn_pct"}
            if unknown:
                raise HTTPException(400, f"không sửa được trường system: {_field_names(unknown)}")
            current_system, _corrupt = _load_system_limits(ctx)
            system_new = dict(current_system)
            for field in ("daily_usd", "monthly_usd"):
                if field in system_patch:
                    value = _number(system_patch, field)
                    if value is not None and value < 0:
                        raise HTTPException(400, f"trường system.{field} không được âm")
                    system_new[field] = value
            if "kaggle_quota_hours" in system_patch:
                hours = _number(system_patch, "kaggle_quota_hours")
                if hours is not None and not 0 < hours <= MAX_KAGGLE_QUOTA_HOURS:
                    raise HTTPException(400, "system.kaggle_quota_hours phải nằm trong 0..168 giờ")
                system_new["kaggle_quota_hours"] = hours
            if "warn_pct" in system_patch:
                warn = _number(system_patch, "warn_pct")
                if warn is None:
                    system_new["warn_pct"] = _SYSTEM_LIMITS_DEFAULT["warn_pct"]
                elif not 0 <= warn <= 100:
                    raise HTTPException(400, "system.warn_pct phải nằm trong 0..100")
                else:
                    system_new["warn_pct"] = warn
        # Apply through the store, one worker at a time (the store validates,
        # backs up and saves each worker's change). The response keeps the
        # router's own `updated` shape and a single backup (the last save's).
        # Both stores are snapshotted first: a failure midway (disk full on
        # worker 2, the system file unwritable) must not leave worker 1
        # changed behind an error response — the whole PUT is one unit.
        try:
            config_snapshot = _snapshot_file(ctx.config_path)
            system_snapshot = _snapshot_file(_system_limits_path(ctx))
        except OSError as exc:
            raise HTTPException(409, "không lưu được giới hạn; thử lại sau") from exc
        applied: list[dict[str, Any]] = []
        backup: Path | None = None
        try:
            for change in updates:
                fields = {k: v for k, v in change.items() if k != "id"}
                if not fields:
                    applied.append({"id": change["id"]})
                    continue
                kwargs: dict[str, Any] = {}
                if "daily_usd" in fields:
                    kwargs["daily_cap_usd"] = fields["daily_usd"]
                if "monthly_usd" in fields:
                    kwargs["monthly_cap_usd"] = fields["monthly_usd"]
                if "kaggle_quota_hours" in fields:
                    kwargs["kaggle_quota_hours"] = fields["kaggle_quota_hours"]
                result = ss.set_limits(ctx.config_path, provider_id=change["id"], **kwargs)
                backup = Path(result["backup"])
                applied.append({"id": change["id"], **fields})
            if has_providers and backup is None:
                # Every entry was a no-op (id only): the old code still saved once
                # and returned that backup, so do the same.
                backup = _save_raw(ctx, wk._load(ctx.config_path))
            if system_new is not None and current_system is not None and system_new != current_system:
                system_backup = _save_system_limits(ctx, system_new)
                if backup is None:
                    backup = system_backup
        except HTTPException:
            _restore_file(ctx.config_path, config_snapshot)
            _restore_file(_system_limits_path(ctx), system_snapshot)
            raise
        except (ValueError, ConfigError) as exc:
            _restore_file(ctx.config_path, config_snapshot)
            _restore_file(_system_limits_path(ctx), system_snapshot)
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            _restore_file(ctx.config_path, config_snapshot)
            _restore_file(_system_limits_path(ctx), system_snapshot)
            raise HTTPException(409, "không lưu được giới hạn; thử lại sau") from exc
        system_now, corrupt_now = _load_system_limits(ctx)
        notes = []
        if applied:
            notes.append("gateway áp dụng trần mới sau khi khởi động lại "
                         "(POST /api/system/restart)")
        if system_patch is not None:
            notes.append("giới hạn toàn hệ đã lưu; gateway chưa áp dụng trần toàn hệ — "
                         "trần theo worker vẫn là trần đang bắt buộc, trần toàn hệ cần "
                         "gói gateway riêng")
        audit(session, "limits_updated",
              detail={"providers": [a["id"] for a in applied],
                      "system": system_patch is not None})
        return {"updated": applied, "backup": str(backup) if backup is not None else None,
                "note": " ".join(notes), "system": {**system_now, "corrupt": corrupt_now}}

    return router


def _save_raw(ctx: Any, raw: dict) -> Path:
    """Write ``config.yaml`` back, validating it first (``workers._save`` keeps
    a ``.bak-<timestamp>`` copy); a bad config is a 400, not a broken file."""
    try:
        return wk._save(ctx.config_path, raw)
    except ConfigError as exc:
        raise HTTPException(400, str(exc)) from exc


__all__ = ["create_router", "RECOVERY_CODE_COUNT", "MAX_KAGGLE_QUOTA_HOURS", "SYSTEM_LIMITS_FILE"]
