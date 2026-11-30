"""Settings router (web/settings_api.py): security status, fresh recovery codes,
ntfy notifications, redacted config backup, per-worker caps + Kaggle quota.

The router is tested on its own FastAPI app with a header-gated fake ``auth``
(the real ``auth`` closure lives inside ``web/app.py: create_app`` and also
enforces the session cookie + CSRF; this router only calls it, so the fake
only needs the same call shape). The store, sealer and config file are real.
No real secret is used anywhere: the TOTP secret, the passwords and the ntfy
URL below are test-only values.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from poc.kaggle_worker.web.settings_api import RECOVERY_CODE_COUNT, create_router  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXP"          # test-only TOTP secret (base32)
PASSWORD = "test-password-123"       # test-only account password
NOW = 1_795_400_000.0
NTFY_URL = "https://ntfy.sh/kite-test-topic-12345"


@pytest.fixture
def site(tmp_path):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    secrets = tmp_path / "secrets"
    (secrets / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    (secrets / "api_key_deepseek").write_text("test-api-key\n")
    raw["providers"].append({
        "id": "deepseek", "adapter": "relay", "enabled": True, "model": "deepseek-chat",
        "capabilities": ["coding"], "quota": {"gpu_seconds": 0, "concurrency": 1},
        "secrets": {"api_key": f"file:{secrets / 'api_key_deepseek'}"},
        "relay": {"kind": "openai", "base_url": "https://api.deepseek.com/v1",
                  "price": {"input": 0.27, "output": 1.1},
                  "caps": {"daily_usd": 5, "monthly_usd": 50}},
    })
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    user_id = store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    user = store.user(user_id)
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: object(),
                     gateway=lambda *args, **kwargs: {}, clock=lambda: clock["now"])
    audit_log: list[tuple] = []

    def audit(session, action, target="", ok=True, detail=None, **_kwargs):
        audit_log.append((action, target, ok, detail))

    def auth(request):
        if request.headers.get("x-test-auth") != "yes":
            raise HTTPException(401, "cần đăng nhập")
        return SimpleNamespace(user=user, ip="127.0.0.1")

    app = FastAPI()
    app.include_router(create_router(ctx, auth, audit))
    client = TestClient(app)
    return {"client": client, "ctx": ctx, "store": store, "user": user, "clock": clock,
            "path": tmp_path, "config": config_path, "audit": audit_log}


def headers() -> dict[str, str]:
    return {"x-test-auth": "yes"}


def code(clock, offset=0) -> str:
    return sec.totp_code(SECRET, int(clock["now"] // 30) + offset)


def test_every_settings_route_needs_a_session(site):
    client = site["client"]
    for method, path in (("GET", "/api/settings/security"), ("POST", "/api/settings/recovery-codes"),
                         ("GET", "/api/settings/notifications"), ("PUT", "/api/settings/notifications"),
                         ("GET", "/api/settings/backup"), ("GET", "/api/settings/limits"),
                         ("PUT", "/api/settings/limits")):
        response = client.request(method, path, json={})
        assert response.status_code == 401, (method, path, response.status_code)


def test_router_only_serves_settings_paths(site):
    # The FastAPI version here includes routers lazily (_IncludedRouter), so the
    # paths are checked on the router itself, not on app.routes.
    router = create_router(site["ctx"], lambda request: None, lambda *args, **kwargs: None)
    paths = [route.path for route in router.routes]
    assert sorted(set(paths)) == ["/api/settings/backup", "/api/settings/limits",
                                  "/api/settings/notifications", "/api/settings/recovery-codes",
                                  "/api/settings/security"], paths


# ------------------------------------------------------------------ security status + recovery codes
def test_security_status_reports_totp_and_codes_left(site):
    response = site["client"].get("/api/settings/security", headers=headers())
    assert response.status_code == 200, response.text
    assert response.json() == {"totp_enabled": True, "recovery_codes_left": 0}


def test_recovery_code_count_is_10_here_and_8_at_totp_confirm(site):
    """Parent decision 30/11, locked: POST /api/settings/recovery-codes issues
    10 codes (RECOVERY_CODE_COUNT), while the first TOTP confirmation
    (POST /api/auth/totp/confirm in app.py, security.RECOVERY_COUNT) issues 8.
    The two paths deliberately differ; the FE renders however many the API
    returns and hard-codes neither number."""
    assert RECOVERY_CODE_COUNT == 10
    assert sec.RECOVERY_COUNT == 8
    assert len(sec.new_recovery_codes()) == 8          # the TOTP-confirm default
    assert len(sec.new_recovery_codes(RECOVERY_CODE_COUNT)) == 10
    response = site["client"].post("/api/settings/recovery-codes", headers=headers(),
                                   json={"password": PASSWORD, "code": code(site["clock"])})
    assert response.status_code == 200, response.text
    assert response.json()["count"] == 10 and len(response.json()["recovery_codes"]) == 10
    assert site["client"].get("/api/settings/security", headers=headers()).json()["recovery_codes_left"] == 10


def test_recovery_codes_need_password_and_current_code(site):
    client = site["client"]
    wrong_password = client.post("/api/settings/recovery-codes", headers=headers(),
                                 json={"password": "wrong-password", "code": code(site["clock"])})
    wrong_code = client.post("/api/settings/recovery-codes", headers=headers(),
                             json={"password": PASSWORD, "code": "000000"})
    assert wrong_password.status_code == 403 and wrong_code.status_code == 403
    assert client.get("/api/settings/security", headers=headers()).json()["recovery_codes_left"] == 0


def test_recovery_codes_are_shown_once_and_only_digests_are_stored(site):
    client, store, user = site["client"], site["store"], site["user"]
    response = client.post("/api/settings/recovery-codes", headers=headers(),
                           json={"password": PASSWORD, "code": code(site["clock"])})
    assert response.status_code == 200, response.text
    codes = response.json()["recovery_codes"]
    assert response.json()["count"] == 10 and len(codes) == 10
    assert all(len(c) == 14 and c[4] == "-" and c[9] == "-" for c in codes)
    assert client.get("/api/settings/security", headers=headers()).json()["recovery_codes_left"] == 10
    # Each code works exactly once, as a login stand-in for the 2FA code.
    assert store.use_recovery_code(user.id, sec.recovery_digest(codes[0])) is True
    assert store.use_recovery_code(user.id, sec.recovery_digest(codes[0])) is False
    assert client.get("/api/settings/security", headers=headers()).json()["recovery_codes_left"] == 9
    # No audit record carries a code in cleartext.
    assert all(c not in json.dumps(detail, ensure_ascii=False, default=str)
               for c in codes for (_a, _t, _o, detail) in site["audit"])
    # A fresh set retires the old one whole.
    again = client.post("/api/settings/recovery-codes", headers=headers(),
                        json={"password": PASSWORD, "code": code(site["clock"], offset=1)})
    assert again.status_code == 200, again.text
    assert store.use_recovery_code(user.id, sec.recovery_digest(codes[1])) is False
    assert set(again.json()["recovery_codes"]).isdisjoint(codes)


def test_five_wrong_reauth_tries_lock_the_account(site):
    client = site["client"]
    for _ in range(5):
        assert client.post("/api/settings/recovery-codes", headers=headers(),
                           json={"password": "wrong-password",
                                 "code": code(site["clock"])}).status_code == 403
    locked = client.post("/api/settings/recovery-codes", headers=headers(),
                         json={"password": PASSWORD, "code": code(site["clock"])})
    assert locked.status_code == 429 and "khóa" in locked.json()["detail"]
    site["clock"]["now"] += 901
    ok = client.post("/api/settings/recovery-codes", headers=headers(),
                     json={"password": PASSWORD, "code": code(site["clock"])})
    assert ok.status_code == 200, ok.text


# ------------------------------------------------------------------ notifications (ntfy)
def test_notifications_start_off_and_reject_bad_input(site):
    client = site["client"]
    assert client.get("/api/settings/notifications", headers=headers()).json() == {
        "enabled": False, "near_cap_pct": 80}
    assert client.put("/api/settings/notifications", headers=headers(),
                      json={"enabled": True}).status_code == 400
    assert client.put("/api/settings/notifications", headers=headers(),
                      json={"enabled": True, "url": "not-a-url"}).status_code == 400
    assert client.put("/api/settings/notifications", headers=headers(),
                      json={"enabled": True, "url": NTFY_URL, "near_cap_pct": 101}).status_code == 400
    assert client.put("/api/settings/notifications", headers=headers(),
                      json={"enabled": True, "url": NTFY_URL, "unknown": 1}).status_code == 400


def test_notifications_enable_stores_a_sealed_secret_and_never_returns_the_url(site):
    client, path = site["client"], site["path"]
    response = client.put("/api/settings/notifications", headers=headers(),
                          json={"enabled": True, "url": NTFY_URL, "near_cap_pct": 90})
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is True and response.json()["near_cap_pct"] == 90
    assert "ntfy.sh" not in response.text and "kite-test-topic" not in response.text
    assert client.get("/api/settings/notifications", headers=headers()).json() == {
        "enabled": True, "near_cap_pct": 90}
    secret_file = path / "secrets" / "ntfy_url"
    assert secret_file.is_file()
    assert "kite-test-topic" not in secret_file.read_text(encoding="utf-8")  # sealed, not plaintext
    assert (path / "config.json").read_text(encoding="utf-8").count("ntfy") >= 1
    assert list(path.glob("config.json.bak-*"))  # _save keeps a backup copy
    off = client.put("/api/settings/notifications", headers=headers(), json={"enabled": False})
    assert off.status_code == 200 and off.json()["enabled"] is False
    assert client.get("/api/settings/notifications", headers=headers()).json()["enabled"] is False


def test_notifications_save_threshold_without_url_reuses_stored_secret(site):
    """Regression (wave 3 review): the FE "Lưu ngưỡng" button sends
    {enabled: true, near_cap_pct} with no URL while ntfy is already on —
    that used to be a 400 ("thiếu trường url"). The stored secret file is
    re-used; a first-time enable with no stored URL is still a 400."""
    client = site["client"]
    assert client.put("/api/settings/notifications", headers=headers(),
                      json={"enabled": True, "near_cap_pct": 80}).status_code == 400
    assert client.put("/api/settings/notifications", headers=headers(),
                      json={"enabled": True, "url": NTFY_URL, "near_cap_pct": 80}).status_code == 200
    saved = client.put("/api/settings/notifications", headers=headers(),
                       json={"enabled": True, "near_cap_pct": 90})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"enabled": True, "near_cap_pct": 90.0,
                            "backup": saved.json()["backup"]}
    assert "ntfy.sh" not in saved.text
    assert client.get("/api/settings/notifications", headers=headers()).json() == {
        "enabled": True, "near_cap_pct": 90}
    # Disable keeps the file, so re-enabling without a URL works too.
    assert client.put("/api/settings/notifications", headers=headers(),
                      json={"enabled": False}).status_code == 200
    again = client.put("/api/settings/notifications", headers=headers(),
                       json={"enabled": True, "near_cap_pct": 85})
    assert again.status_code == 200, again.text
    assert client.get("/api/settings/notifications", headers=headers()).json()["near_cap_pct"] == 85


# ------------------------------------------------------------------ backup
def test_backup_is_redacted_and_downloadable(site):
    client = site["client"]
    response = client.get("/api/settings/backup", headers=headers())
    assert response.status_code == 200, response.text
    assert "attachment" in response.headers["content-disposition"]
    payload = response.json()
    assert payload["providers"][0]["id"] == "kaggle-han"
    assert payload["notify"] == {"configured": False, "near_cap_pct": 80}
    assert "w" * 32 not in response.text            # the worker token never leaves the machine
    assert "KGAT_secret" not in response.text       # nor the Kaggle API token
    assert "test-api-key" not in response.text


# ------------------------------------------------------------------ limits and cost
def test_limits_list_shows_caps_and_kaggle_quota_hours(site):
    rows = site["client"].get("/api/settings/limits", headers=headers()).json()["providers"]
    kaggle = next(r for r in rows if r["id"] == "kaggle-han")
    relay = next(r for r in rows if r["id"] == "deepseek")
    assert kaggle == {"id": "kaggle-han", "adapter": "pull", "label": None, "relay": False, "kaggle": True,
                      "daily_usd": None, "monthly_usd": None, "kaggle_quota_hours": 30.0}
    assert relay["daily_usd"] == 5 and relay["monthly_usd"] == 50 and relay["kaggle_quota_hours"] is None


def test_limits_update_writes_config_and_gateway_note(site):
    client, ctx = site["client"], site["ctx"]
    response = client.put("/api/settings/limits", headers=headers(), json={"providers": [
        {"id": "kaggle-han", "kaggle_quota_hours": 20},
        {"id": "deepseek", "daily_usd": 10, "monthly_usd": None}]})
    assert response.status_code == 200, response.text
    assert response.json()["updated"] == [
        {"id": "kaggle-han", "kaggle_quota_hours": 20},
        {"id": "deepseek", "daily_usd": 10, "monthly_usd": None}]
    assert "khởi động lại" in response.json()["note"]
    config = ctx.config()   # re-read: _save replaced the file, so the mtime cache reloads
    kaggle = next(p for p in config.providers if p.id == "kaggle-han")
    relay = next(p for p in config.providers if p.id == "deepseek")
    assert kaggle.quota_gpu_seconds == 20 * 3600
    assert relay.relay.daily_cap == 10 and relay.relay.monthly_cap is None


def test_limits_update_rejects_wrong_worker_wrong_kind_and_bad_values(site):
    client = site["client"]
    cases = [
        {"providers": []},
        {"providers": [{"id": "no-such-worker", "kaggle_quota_hours": 5}]},
        {"providers": [{"id": "kaggle-han", "daily_usd": 5}]},        # a Kaggle worker has no USD caps
        {"providers": [{"id": "deepseek", "kaggle_quota_hours": 5}]},  # a relay worker has no GPU quota
        {"providers": [{"id": "kaggle-han", "kaggle_quota_hours": 0}]},
        {"providers": [{"id": "kaggle-han", "kaggle_quota_hours": 200}]},
        {"providers": [{"id": "deepseek", "daily_usd": -1}]},
        {"providers": [{"id": "deepseek", "daily_usd": "nhiều"}]},
        {"providers": [{"id": "deepseek", "daily_usd": 5, "surprise": 1}]},
    ]
    for body in cases:
        response = client.put("/api/settings/limits", headers=headers(), json=body)
        assert response.status_code == 400, (body, response.status_code, response.text)
    # Nothing above wrote anything: the quota is still the fixture's 30 h.
    assert site["ctx"].config().providers[0].quota_gpu_seconds == 108000
