"""State for the Settings page (``poc/kaggle_worker/web/settings_store.py``).

One place for everything the Settings page persists, so the page never reaches
into the web tables or ``config.yaml`` on its own. Nothing here changes the
shared files: ``db.py``, ``store.py`` and ``config.py`` are only read (and
``config.py``'s validators are reused, never edited); ``workers._save`` is the
only way ``config.yaml`` is written, so every write is validated first, keeps
a ``.bak-<timestamp>`` backup, and replaces the file atomically.

How each group is stored
-------------------------
* **Account** — the web ``users`` / ``recovery_codes`` tables (``db.Store``).
  The password is an argon2 hash (``security.hash_password``); the TOTP secret
  is sealed with the web ``Sealer`` (AES-256-GCM, key in a 0600 file), never
  plaintext; recovery codes are stored only as digests
  (``security.recovery_digest``) with a ``used_at`` timestamp, so a database
  copy alone cannot log in. Lockout is the same rule the sign-in route uses
  (``app.register_failure``): 5 wrong tries lock the account for 15 minutes,
  and a lock that has already expired restarts the count from zero (decay),
  so the owner is never one typo away from a fresh lock for the rest of time.
* **Notifications** — ``config.yaml`` ``notify`` only. The ntfy topic URL is a
  capability URL (whoever knows it can publish to the topic), so it is kept
  in its own 0600 secret file (``secrets/ntfy_url``, sealed under the web key
  when a sealer is given) and ``config.yaml`` holds only the ``file:PATH``
  reference. ``enabled`` is exactly ``notify.ntfy is not None``: disabling
  removes the whole ``notify`` section (like ``kite notify off``) but keeps
  the secret file, so re-enabling needs no retyped URL. The URL itself is
  never returned by any function here.
* **Limits & cost** — ``config.yaml`` only: relay ``caps.daily_usd`` /
  ``caps.monthly_usd`` (per worker, or every relay worker at once) and pull
  ``quota.gpu_seconds`` (the Kaggle weekly GPU quota, set in hours). The caps
  are enforced where money is actually held: ``SpendLedger.reserve`` refuses
  a hold whose settled + held + estimate would pass a cap, so a cap saved
  here is what the next request is checked against — see
  :func:`reserve_for_estimate`. A gateway restart is needed before a changed
  cap reaches a running gateway (config is read at startup), like any other
  ``config.yaml`` edit.
* **Backup** — two different things, kept apart on purpose. :func:`snapshot_config`
  writes a *redacted* copy (``config.redact_config``: secret values become
  ``"<reference-redacted>"``) for inspection or off-machine reference; it can
  never restore anything, because the secrets are not in it. Rollback uses
  the ``.bak-<timestamp>`` files :func:`_save` writes next to ``config.yaml``:
  :func:`rollback_config` validates the backup, then writes it back through
  the same validated atomic save — which itself keeps a backup of the
  pre-rollback file, so a rollback can be rolled back.

Idempotency and secrets
-----------------------
Writing the same limits or the same notify settings twice leaves
``config.yaml`` byte-identical (a fresh ``.bak`` file is still created on each
write — that is ``workers._save``'s rule, not a content change). Re-running a
notify enable with the same URL rewrites the secret file (different bytes
when sealed, same effective value). Setting the same password twice re-hashes
(argon2 salts), so the stored hash changes while the password stays valid.
Nothing in this module logs: no secret, hash, code or URL is ever passed to a
logger, and no function returns a plaintext secret except the two one-time
hand-outs (a fresh TOTP secret, fresh recovery codes), which the caller must
show once and drop.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any

from .. import notify as _notify
from ..config import KiteConfig, NotifyConfig, load_config, redact_config, validate_config
from ..relay import RelaySpec, SpendLedger
from . import security as sec
from .workers import _load as _load_raw, _save as _save_raw, write_secret

__all__ = [
    "SettingsError",
    "LOCK_AFTER", "LOCK_SECONDS", "MAX_KAGGLE_QUOTA_HOURS", "NTFY_SECRET_NAME",
    "set_password", "begin_totp_rotation", "confirm_totp_rotation",
    "regenerate_recovery_codes", "use_recovery_code",
    "register_failure", "clear_failures", "is_locked", "account_summary",
    "set_notify", "notify_status",
    "set_limits", "limits_view", "reserve_for_estimate",
    "snapshot_config", "list_backups", "rollback_config",
]

LOCK_AFTER, LOCK_SECONDS = 5, 900          # same rule as the sign-in route (web/app.py)
MAX_KAGGLE_QUOTA_HOURS = 168.0             # one week of GPU hours, the Kaggle quota window
NTFY_SECRET_NAME = "ntfy_url"

_UNSET: Any = object()                      # "argument not passed" (None means "remove the cap")


class SettingsError(ValueError):
    """A Settings value is invalid, or the named worker/config does not exist."""


# ------------------------------------------------------------------ account
def set_password(store, user_id: int, new_password: str, *, now: float | None = None) -> None:
    """Replace the account's password hash. The caller must already have
    re-proved both factors (see ``app.check_second_factor``); this only
    validates the new password and stores its argon2 hash. It does not clear
    the failure counter — a successful sign-in does that (``clear_failures``)."""
    problem = sec.password_problem(new_password)
    if problem is not None:
        raise SettingsError(problem)
    store.update_user(user_id, password_hash=sec.hash_password(new_password),
                      password_changed_at=now if now is not None else time.time())


def begin_totp_rotation(store, user_id: int, sealer, username: str) -> tuple[str, str]:
    """Start a 2FA key change: a fresh secret, sealed into ``totp_pending``.
    Returns ``(secret, otpauth_uri)`` — the only time the plaintext secret
    exists outside the sealed store; show it once (QR code), then drop it.
    The old secret stays live until :func:`confirm_totp_rotation` succeeds."""
    secret = sec.new_totp_secret()
    store.update_user(user_id, totp_pending=sealer.seal(secret))
    return secret, sec.otpauth_uri(secret, username)


def confirm_totp_rotation(store, user_id: int, sealer, code: str, *, now: float) -> list[str] | None:
    """Finish a 2FA key change: the code must match the *pending* secret.
    On success the pending secret becomes the live one, the pending slot is
    cleared, and a fresh set of recovery codes is issued (the old codes were
    tied to the old key) — returned once, or None when the code is wrong or
    no rotation is pending. A wrong code changes nothing. The fresh set has
    ``security.RECOVERY_COUNT`` (8) codes — the first-enrolment count, NOT
    the 10 codes ``settings_api`` re-issues on POST /api/settings/recovery-codes
    (deliberate difference, see that module's docstring)."""
    user = store.user(user_id)
    if user is None or not user.totp_pending:
        return None
    try:
        pending = sealer.unseal(user.totp_pending)
    except Exception as exc:
        raise SettingsError("the pending 2FA secret cannot be opened (web key changed?)") from exc
    counter = sec.verify_totp(pending, code, now=now, last_counter=0)
    if counter is None:
        return None
    store.update_user(user_id, totp_secret=user.totp_pending, totp_pending=None, totp_last=counter)
    return regenerate_recovery_codes(store, user_id)


def regenerate_recovery_codes(store, user_id: int) -> list[str]:
    """Replace the account's recovery codes whole (a new 2FA key retires the
    previous set). Returns the fresh codes once; only their digests are
    stored, so a database copy alone cannot log in. The set has
    ``security.RECOVERY_COUNT`` (8) codes — the first-enrolment count. The
    settings router re-issues 10 instead (``settings_api.RECOVERY_CODE_COUNT``);
    that is a different endpoint with its own count, deliberate (see
    ``settings_api``'s module docstring), not a second copy of this function."""
    codes = sec.new_recovery_codes()
    store.replace_recovery_codes(user_id, [sec.recovery_digest(c) for c in codes])
    return codes


def use_recovery_code(store, user_id: int, code: str) -> bool:
    """Spend one recovery code: True only the first time its digest is
    presented (the store guards the update on ``used_at IS NULL``)."""
    return bool(store.use_recovery_code(user_id, sec.recovery_digest(code)))


def register_failure(store, user, *, now: float, lock_after: int = LOCK_AFTER,
                     lock_seconds: float = LOCK_SECONDS) -> bool:
    """One more wrong try against the account (sign-in or re-authentication —
    both count the same). True when this try locks the account. A lock that
    has already expired restarts the count from zero (decay). Mirrors
    ``app.register_failure`` exactly; the lock itself is audited by the
    caller, not here."""
    base = 0 if 0 < user.locked_until <= now else user.failed
    failed = base + 1
    locked = failed >= lock_after
    store.update_user(user.id, failed=failed,
                      locked_until=now + lock_seconds if locked else (0.0 if base == 0
                                                                     else user.locked_until))
    return locked


def clear_failures(store, user_id: int) -> None:
    """A successful sign-in clears the failure counter and any lock."""
    store.update_user(user_id, failed=0, locked_until=0.0)


def is_locked(user, now: float) -> bool:
    return bool(user is not None and user.locked_until > now)


def account_summary(store, user_id: int) -> dict[str, Any]:
    """What the Settings page may show about the account. No secret material:
    no hash, no sealed blob, no code — only whether 2FA is on, the failure
    count, the lock, and how many recovery codes are still unspent."""
    user = store.user(user_id)
    if user is None:
        raise SettingsError(f"no account with id {user_id}")
    return {
        "username": user.username,
        "totp_enabled": bool(user.totp_secret),
        "totp_rotation_pending": bool(user.totp_pending),
        "failed_attempts": user.failed,
        "locked_until": user.locked_until,
        "recovery_codes_left": store.recovery_codes_left(user_id),
    }


# ------------------------------------------------------------------ notifications
def set_notify(config_path: Path, secrets_dir: Path, *, enabled: bool,
               url: str | None = None, near_cap_pct: float | None = None,
               sealer=None) -> dict[str, Any]:
    """Save the notification settings into ``config.yaml`` (validated, backed
    up, atomic — see :func:`rollback_config`).

    ``enabled=True`` needs a URL the first time (later enables reuse the
    stored secret file, so ``url`` may be omitted). ``enabled=False`` removes
    the whole ``notify`` section (like ``kite notify off``) but keeps the
    secret file; a ``url`` given while disabling is ignored, like the router
    (``settings_api`` never reads it on disable). ``near_cap_pct`` is the
    spend level (percent of a worker's daily/monthly cap) at which the
    "near cap" warning starts; ``None`` leaves it as it is. The range is
    0..100, like the router — 0 means "warn as soon as any spend happens".
    (Note: ``config._validate_notify`` still rejects 0 at save time, so an
    end-to-end 0 needs that validator changed too — flagged for the
    coordinator, this store no longer rejects 0 on its own.)"""
    if near_cap_pct is not None and (isinstance(near_cap_pct, bool)
                                     or not isinstance(near_cap_pct, (int, float))
                                     or not 0 <= near_cap_pct <= 100):
        raise SettingsError("near_cap_pct must be between 0 and 100")
    secret_file = Path(secrets_dir) / NTFY_SECRET_NAME
    if url is not None and enabled:
        _notify.split_url(url)                       # raises ValueError on a malformed URL
        write_secret(secret_file, url, sealer=sealer)
    if enabled and not secret_file.is_file():
        raise SettingsError("enabling notifications needs an ntfy URL first")
    raw = _load_raw(Path(config_path))
    if not enabled:
        raw.pop("notify", None)                     # like `kite notify off` / the router
        backup = _save_raw(Path(config_path), raw)
        return {"enabled": False,
                "near_cap_pct": float(NotifyConfig().near_cap_pct), "backup": str(backup)}
    notify = raw.get("notify")
    if notify is None:
        notify = raw["notify"] = {}
    if not isinstance(notify, dict):
        raise SettingsError("config notify must be an object")
    notify["ntfy"] = f"file:{secret_file}"
    if near_cap_pct is not None:
        notify["near_cap_pct"] = float(near_cap_pct)
    backup = _save_raw(Path(config_path), raw)
    return {"enabled": enabled, "near_cap_pct": float(notify.get("near_cap_pct", 80)),
            "backup": str(backup)}


def notify_status(config: KiteConfig) -> dict[str, Any]:
    """What the Settings page may show about notifications: on/off and the
    warning threshold. The topic URL itself is never returned."""
    return {"enabled": bool(config.notify.ntfy), "near_cap_pct": config.notify.near_cap_pct}


# ------------------------------------------------------------------ limits & cost
def _validate_cap(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value \
            or value in (float("inf"), float("-inf")) or value < 0:
        raise SettingsError(f"{name} must be a non-negative number of USD, or None for no cap")
    return float(value)


def set_limits(config_path: Path, *, daily_cap_usd: Any = _UNSET, monthly_cap_usd: Any = _UNSET,
               kaggle_quota_hours: Any = _UNSET, provider_id: str | None = None) -> dict[str, Any]:
    """Save spend/quota limits into ``config.yaml`` (validated, backed up,
    atomic). ``None`` clears a USD cap (stored as null, like the router);
    an omitted argument leaves it alone.

    * ``daily_cap_usd`` / ``monthly_cap_usd`` — USD caps on every relay
      worker (or only ``provider_id``, which must then be a relay worker).
      ``SpendLedger.reserve`` enforces them before a paid request runs.
    * ``kaggle_quota_hours`` — the weekly Kaggle GPU quota in hours, written
      as ``quota.gpu_seconds`` (rounded, like the router) on every pull
      worker *with a launch* (or only ``provider_id``, which must then be a
      pull worker with a launch — the router refuses a quota for a worker
      that does not run on Kaggle). 0 < hours <= 168. ``None`` is rejected:
      the router returns 400 for a null quota instead of writing
      ``gpu_seconds = 0`` (the old behaviour here), because 0 would silently
      look like "no GPU at all".

    Returns what changed and the backup file, so the change can be rolled
    back with :func:`rollback_config`. Re-saving the same values leaves the
    file byte-identical (a fresh ``.bak`` is still created on each write)."""
    daily = _validate_cap(daily_cap_usd, "daily_cap_usd") if daily_cap_usd is not _UNSET else _UNSET
    monthly = _validate_cap(monthly_cap_usd, "monthly_cap_usd") if monthly_cap_usd is not _UNSET else _UNSET
    if kaggle_quota_hours is not _UNSET:
        if (kaggle_quota_hours is None or isinstance(kaggle_quota_hours, bool)
                or not isinstance(kaggle_quota_hours, (int, float))
                or not 0 < kaggle_quota_hours <= MAX_KAGGLE_QUOTA_HOURS):
            raise SettingsError(
                f"kaggle_quota_hours must be between 0 and {MAX_KAGGLE_QUOTA_HOURS:g}")
    path = Path(config_path)
    raw = _load_raw(path)
    providers = raw.get("providers")
    if not isinstance(providers, list):
        raise SettingsError("config providers must be a list")
    if provider_id is not None and not any(p.get("id") == provider_id for p in providers
                                           if isinstance(p, dict)):
        raise SettingsError(f"no worker {provider_id} in config.yaml")
    changed: dict[str, Any] = {}
    for provider in providers:
        if not isinstance(provider, dict):
            continue
        if provider_id is not None and provider.get("id") != provider_id:
            continue
        if daily is not _UNSET or monthly is not _UNSET:
            if provider.get("adapter") != "relay":
                if provider_id is not None:
                    raise SettingsError(f"worker {provider_id} is not a relay worker (no USD caps)")
                # Caps do not apply to this worker; fall through to the quota below.
            else:
                relay = provider.get("relay")
                if not isinstance(relay, dict):
                    raise SettingsError(f"worker {provider.get('id')} is a relay worker without a relay block")
                caps = relay.setdefault("caps", {})
                if daily is not _UNSET:
                    caps["daily_usd"] = daily        # None clears the cap (stored as null)
                if monthly is not _UNSET:
                    caps["monthly_usd"] = monthly    # (router standard, not pop)
                changed.setdefault("relay_caps", {})[provider["id"]] = dict(caps)
        if kaggle_quota_hours is not _UNSET:
            if provider.get("adapter") != "pull" or provider.get("launch") is None:
                if provider_id is not None:
                    raise SettingsError(
                        f"worker {provider_id} does not run on Kaggle (no launch), "
                        "so it has no GPU quota")
                continue
            quota = provider.setdefault("quota", {})
            quota["gpu_seconds"] = round(float(kaggle_quota_hours) * 3600)
            changed.setdefault("kaggle_quota_hours", {})[provider["id"]] = kaggle_quota_hours
    if not changed:
        raise SettingsError("nothing to change: no matching worker for the given limits")
    backup = _save_raw(path, raw)
    return {"changed": changed, "backup": str(backup)}


def limits_view(config: KiteConfig) -> dict[str, Any]:
    """The limits as the validated config has them, per worker: relay USD
    caps and pull Kaggle quota in hours (a pull worker without a launch has
    no quota row — the router shows ``None`` for it — and hours are rounded
    to 2 decimals, like the router's limits list)."""
    relay_caps, quota_hours = {}, {}
    for provider in config.providers:
        if provider.relay is not None:
            relay_caps[provider.effective_worker_id] = {
                "daily_usd": provider.relay.daily_cap, "monthly_usd": provider.relay.monthly_cap}
        if provider.adapter == "pull" and provider.launch is not None:
            quota_hours[provider.effective_worker_id] = round(provider.quota_gpu_seconds / 3600, 2)
    return {"relay_caps": relay_caps, "kaggle_quota_hours": quota_hours}


def reserve_for_estimate(ledger: SpendLedger, spec: RelaySpec, estimate: float,
                         *, now: float | None = None) -> str | None:
    """Hold ``estimate`` USD against ``spec``'s caps (the caps
    :func:`set_limits` saved, as the gateway built them into the spec): a
    reservation id, or None when settled + held + estimate would pass a cap.
    The check and the hold are one step, so two serve loops of the same
    worker cannot both pass. Release with ``ledger.release`` (never charged)
    or settle with ``ledger.settle`` (counts what was really spent)."""
    return ledger.reserve(spec, estimate, now)


# ------------------------------------------------------------------ backup & rollback
def snapshot_config(config_path: Path, dest_dir: Path, *, now: float | None = None) -> Path:
    """Write a *redacted* snapshot of ``config.yaml`` for inspection or
    off-machine reference: secret values are ``"<reference-redacted>"`` (see
    ``config.redact_config``), and the file records the SHA-256 of the raw
    config it was taken from. 0600, atomic. This snapshot can never restore
    anything — use :func:`rollback_config` with a ``.bak`` file for that."""
    path = Path(config_path)
    raw_bytes = path.read_bytes()
    redacted = redact_config(load_config(path))
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now if now is not None else time.time()))
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    payload = {"snapshot": "kite-settings-v1", "source": str(path.resolve()),
               "source_sha256": hashlib.sha256(raw_bytes).hexdigest(), "created_at": stamp,
               "config": redacted}
    target = dest / f"config-snapshot-{stamp}.json"
    temp = target.with_name(target.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    os.replace(temp, target)
    return target


def list_backups(config_path: Path) -> list[Path]:
    """The ``.bak-<timestamp>`` files next to ``config.yaml``, oldest first —
    the rollback points every validated save leaves behind."""
    path = Path(config_path)
    return sorted(path.parent.glob(f"{path.name}.bak-*"))


def rollback_config(config_path: Path, backup_path: Path) -> Path:
    """Restore ``config.yaml`` from one of its ``.bak`` files. The backup is
    validated before anything is written, and the write itself goes through
    the same validated atomic save — so the pre-rollback file is kept as a
    fresh ``.bak`` and this rollback can itself be rolled back. Returns that
    fresh backup's path. Raises :class:`SettingsError` for a backup that is
    not a sibling ``.bak`` file of this config, :class:`ConfigError` for a
    backup that no longer validates."""
    path, backup = Path(config_path), Path(backup_path)
    if backup.parent.resolve() != path.parent.resolve() or not backup.name.startswith(path.name + ".bak-"):
        raise SettingsError(f"{backup} is not a backup of {path}")
    if not backup.is_file():
        raise SettingsError(f"backup {backup} does not exist")
    raw = _load_raw(backup)
    validate_config(raw)                       # a damaged backup must never overwrite a good config
    return _save_raw(path, raw)
