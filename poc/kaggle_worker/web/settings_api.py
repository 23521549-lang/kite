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

- ``GET /api/settings/security`` — TOTP on/off + how many recovery codes are
  still unused (a count only; the codes themselves are never listed again).
- ``POST /api/settings/recovery-codes`` — a fresh set of 10 recovery codes,
  shown exactly once; only their digests are stored (``security.py``).
  Needs a fresh password + current 2FA code, with the same failure counter
  and lock as signing in (``web/app.py: check_second_factor``).

  Recovery-code count, 10 vs 8 — deliberate, locked by test (parent decision
  30/11): this endpoint issues ``RECOVERY_CODE_COUNT = 10`` codes, while the
  first TOTP confirmation (``POST /api/auth/totp/confirm`` in ``app.py``,
  and ``settings_store.confirm_totp_rotation``) issues
  ``security.RECOVERY_COUNT = 8`` codes. The two paths are different
  operations (re-issuing a set vs. first enrolment) and keep their own
  counts; neither is a bug in the other. The front end must render however
  many codes the API actually returns (``len(recovery_codes)`` / ``count``)
  and must NOT hard-code 8 or 10. For the same reason this endpoint does
  NOT call ``settings_store.regenerate_recovery_codes`` (8 codes); only the
  failure counter / lock around re-authentication comes from the store
  (``register_failure`` / ``clear_failures``).
- ``GET`` / ``PUT /api/settings/notifications`` — ntfy on/off + topic URL +
  near-cap threshold, through ``settings_store.set_notify`` (validated,
  backed up, atomic) and ``notify_status`` for the read. The URL is written
  to the same 0600 secret file ``kite notify setup`` uses (``secrets/ntfy_url``,
  sealed under the web key by ``workers.write_secret``); it is NEVER returned
  to the client or logged.
  Enabling (or saving only ``near_cap_pct``) without a URL re-uses the
  stored secret file when one exists; only a first-time enable with no
  stored URL is a 400. Disabling removes the whole ``notify`` section
  (like ``kite notify off``); the secret file stays.
- ``GET /api/settings/backup`` — the config as JSON, redacted by
  ``config.redact_config`` (secret values never resolved, never sent).
- ``GET`` / ``PUT /api/settings/limits`` — per-worker daily/monthly USD caps
  (relay workers only) and the Kaggle GPU quota in hours (workers with a
  launch only), read through ``settings_store.limits_view`` and written
  through ``settings_store.set_limits`` (one validated, backed-up save per
  worker). The gateway reads the config at start, so a new cap/quota
  applies after a gateway restart (``POST /api/system/restart``).

Deliberately NOT here — TOTP off. ``web/app.py: login`` verifies a TOTP code
against ``totp_secret`` unconditionally; clearing that secret would make
signing in fail (unsealing an empty value raises). Turning 2FA off needs a
login change in ``app.py`` first, which is outside this router's scope
(shared file, not to be touched by this lane).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from ..config import ConfigError, redact_config
from . import security as sec
from . import settings_store as ss
from . import workers as wk

# Same limits as web/app.py (LOCK_AFTER / LOCK_SECONDS / IP_LIMIT / IP_WINDOW):
# 5 wrong re-authentication tries lock the account for 15 minutes; 20 wrong
# tries from one address in 15 minutes block that address. The try count
# itself lives in settings_store.register_failure (LOCK_AFTER); only the
# lock length is needed here, for the lockout audit detail.
_LOCK_SECONDS = 900
_IP_LIMIT, _IP_WINDOW = 20, 900

RECOVERY_CODE_COUNT = 10          # this endpoint issues 10 codes; the first TOTP
                                  # confirmation issues security.RECOVERY_COUNT (8) instead —
                                  # deliberate (see module docstring), FE renders the count returned
MAX_KAGGLE_QUOTA_HOURS = 168.0   # one week: a weekly GPU quota cannot exceed the week itself
_NTFY_SECRET_NAME = "ntfy_url"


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
    if not sec.verify_password(user.password_hash, password) or counter is None:
        ctx.store.attempt(ip, user.username, False)
        _register_failure(ctx, user, ip, now)
        audit(session, "reauth", ok=False)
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
        return {"totp_enabled": summary["totp_enabled"],
                "recovery_codes_left": summary["recovery_codes_left"]}

    @router.post("/api/settings/recovery-codes")
    async def regenerate_recovery_codes(request: Request):
        session = auth(request)
        body = await _body(request)
        for field in ("password", "code"):
            if field not in body or not isinstance(body[field], str):
                raise HTTPException(400, f"thiếu trường {field}")
        counter = _reauth(ctx, session, audit, body["password"], body["code"])
        codes = sec.new_recovery_codes(RECOVERY_CODE_COUNT)
        ctx.store.replace_recovery_codes(session.user.id, [sec.recovery_digest(c) for c in codes])
        ctx.store.update_user(session.user.id, totp_last=counter)
        audit(session, "recovery_codes_regenerated", detail={"count": len(codes)})
        # The codes are returned exactly once and never logged or stored in
        # cleartext; dismissing them loses them for good.
        return {"ok": True, "recovery_codes": codes, "count": len(codes),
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
            raise HTTPException(400, f"không sửa được trường: {', '.join(sorted(unknown))}")
        if "enabled" not in body or not isinstance(body["enabled"], bool):
            raise HTTPException(400, "thiếu trường enabled (true/false)")
        pct = None
        if "near_cap_pct" in body:
            pct = _number(body, "near_cap_pct")
            if pct is None or not 0 <= pct <= 100:
                raise HTTPException(400, "near_cap_pct phải nằm trong 0..100")
        url = body.get("url")
        # A blank URL means "no URL given": re-use the stored secret file,
        # like before (the store would treat "" as a malformed URL).
        url_arg = url.strip() if isinstance(url, str) and url.strip() else None
        try:
            result = ss.set_notify(ctx.config_path, _ntfy_secret_path(ctx).parent,
                                   enabled=body["enabled"], url=url_arg,
                                   near_cap_pct=pct, sealer=ctx.sealer)
        except (ValueError, ConfigError) as exc:
            raise HTTPException(400, str(exc)) from exc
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
        return {"providers": rows}

    @router.put("/api/settings/limits")
    async def update_limits(request: Request):
        session = auth(request)
        body = await _body(request)
        entries = body.get("providers")
        if not isinstance(entries, list) or not entries:
            raise HTTPException(400, "providers phải là danh sách worker cần sửa (ít nhất 1)")
        known = {p.id: p for p in ctx.config().providers}
        updates: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise HTTPException(400, "mỗi worker phải là một object JSON")
            unknown = set(entry) - {"id", "daily_usd", "monthly_usd", "kaggle_quota_hours"}
            if unknown:
                raise HTTPException(400, f"không sửa được trường: {', '.join(sorted(unknown))}")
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
        # Apply through the store, one worker at a time (the store validates,
        # backs up and saves each worker's change). The response keeps the
        # router's own `updated` shape and a single backup (the last save's).
        applied: list[dict[str, Any]] = []
        backup: Path | None = None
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
            try:
                result = ss.set_limits(ctx.config_path, provider_id=change["id"], **kwargs)
            except (ValueError, ConfigError) as exc:
                raise HTTPException(400, str(exc)) from exc
            backup = Path(result["backup"])
            applied.append({"id": change["id"], **fields})
        if backup is None:
            # Every entry was a no-op (id only): the old code still saved once
            # and returned that backup, so do the same.
            backup = _save_raw(ctx, wk._load(ctx.config_path))
        audit(session, "limits_updated", detail={"providers": [a["id"] for a in applied]})
        return {"updated": applied, "backup": str(backup),
                "note": "gateway áp dụng trần mới sau khi khởi động lại (POST /api/system/restart)"}

    return router


def _save_raw(ctx: Any, raw: dict) -> Path:
    """Write ``config.yaml`` back, validating it first (``workers._save`` keeps
    a ``.bak-<timestamp>`` copy); a bad config is a 400, not a broken file."""
    try:
        return wk._save(ctx.config_path, raw)
    except ConfigError as exc:
        raise HTTPException(400, str(exc)) from exc


__all__ = ["create_router", "RECOVERY_CODE_COUNT", "MAX_KAGGLE_QUOTA_HOURS"]
