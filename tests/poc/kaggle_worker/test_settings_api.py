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
import threading
import time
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


def codes_left(site) -> int:
    """recovery_codes_left as the Settings page sees it (GET /api/settings/security)."""
    response = site["client"].get("/api/settings/security", headers=headers())
    assert response.status_code == 200, response.text
    return response.json()["recovery_codes_left"]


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
    assert response.json() == {"totp_enabled": True, "totp_rotation_pending": False,
                               "recovery_codes_left": 0}


def test_security_status_rotation_pending_is_a_bare_bool(site):
    """totp_rotation_pending lets the Settings page restore the "waiting
    for the new app" block after a reload (lane r6-totp-pending). It must
    be a bare bool in both states: the pending key — cleartext or sealed —
    and the active key never appear in the response."""
    client, store, user = site["client"], site["store"], site["user"]
    before = client.get("/api/settings/security", headers=headers())
    assert before.status_code == 200, before.text
    assert before.json()["totp_rotation_pending"] is False

    pending_secret = "JBSWY3DPEHPK3PXQ"          # test-only pending key
    sealed = site["ctx"].sealer.seal(pending_secret)
    store.update_user(user.id, totp_pending=sealed)
    during = client.get("/api/settings/security", headers=headers())
    assert during.status_code == 200, during.text
    assert during.json() == {"totp_enabled": True, "totp_rotation_pending": True,
                             "recovery_codes_left": 0}
    assert pending_secret not in during.text
    assert sealed not in during.text
    assert SECRET not in during.text

    store.update_user(user.id, totp_pending=None)
    after = client.get("/api/settings/security", headers=headers())
    assert after.json()["totp_rotation_pending"] is False


def test_recovery_code_count_is_10_on_both_paths(site):
    """Thuận's decision 02/12, locked: both paths issue 10 codes from the
    one shared constant — POST /api/settings/recovery-codes here
    (RECOVERY_CODE_COUNT) and the first TOTP confirmation
    (POST /api/auth/totp/confirm in app.py, security.RECOVERY_COUNT, whose
    HTTP-level count test_web.py locks at 10). The FE renders however many
    the API returns and hard-codes no number."""
    assert RECOVERY_CODE_COUNT == 10
    assert sec.RECOVERY_COUNT == 10
    assert RECOVERY_CODE_COUNT == sec.RECOVERY_COUNT   # one constant, not two numbers
    assert len(sec.new_recovery_codes()) == 10         # the TOTP-confirm default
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


# ------------------------------------------------------------------ recovery-code edge cases (8→10)
def test_legacy_8_code_set_still_works_after_count_became_10(site):
    """Edge case of the 8→10 change (Thuận 02/12): a set issued under the
    old count keeps working until a new set replaces it. Codes are stored
    one digest per row (db.Store.replace_recovery_codes), so the constant
    only sizes *new* sets — it cannot retire stored ones. Spending here
    goes through store.use_recovery_code, the exact call the login route
    makes (web/app.py); the HTTP login itself is locked in test_web.py
    (test_a_recovery_code_signs_in_once_and_only_once)."""
    store, user = site["store"], site["user"]
    assert sec.RECOVERY_COUNT == 10            # the constant already moved
    legacy = sec.new_recovery_codes(8)         # a set as issued before the change
    store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in legacy])
    assert codes_left(site) == 8               # counted from stored rows, not the constant
    assert store.use_recovery_code(user.id, sec.recovery_digest(legacy[0])) is True
    assert codes_left(site) == 7 and store.recovery_codes_left(user.id) == 7
    # Typed sloppily (lowercase, no dashes) an old code still matches its digest.
    assert store.use_recovery_code(
        user.id, sec.recovery_digest(legacy[1].lower().replace("-", ""))) is True
    assert codes_left(site) == 6
    # The rest of the legacy set is untouched by the constant change.
    for expected_left, old in zip(range(5, -1, -1), legacy[2:]):
        assert store.use_recovery_code(user.id, sec.recovery_digest(old)) is True
        assert codes_left(site) == expected_left


def test_regeneration_retires_every_legacy_code_and_new_set_spends_to_zero(site):
    """A fresh set replaces the old one whole: every legacy code — spent or
    not — is refused afterwards, the new set counts 10, and spending it
    down walks recovery_codes_left 9..0 with no step skipped or repeated."""
    client, store, user = site["client"], site["store"], site["user"]
    legacy = sec.new_recovery_codes(8)
    store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in legacy])
    assert store.use_recovery_code(user.id, sec.recovery_digest(legacy[0])) is True
    assert codes_left(site) == 7
    response = client.post("/api/settings/recovery-codes", headers=headers(),
                           json={"password": PASSWORD, "code": code(site["clock"])})
    assert response.status_code == 200, response.text
    fresh = response.json()["recovery_codes"]
    assert len(fresh) == 10 and set(fresh).isdisjoint(legacy)
    assert codes_left(site) == 10
    for old in legacy:                          # spent and unspent alike: all retired
        assert store.use_recovery_code(user.id, sec.recovery_digest(old)) is False
    assert codes_left(site) == 10               # refused tries spend nothing
    for expected_left, new in zip(range(9, -1, -1), fresh):
        assert store.use_recovery_code(user.id, sec.recovery_digest(new)) is True
        assert codes_left(site) == expected_left
    assert store.use_recovery_code(user.id, sec.recovery_digest(fresh[0])) is False
    assert codes_left(site) == 0                # exhausted: stays at 0, never negative


def test_recovery_code_is_one_time_and_failed_spends_do_not_decrement(site):
    """One-time means one time: re-presenting a spent code — even typed
    sloppily, which normalizes to the same digest — is refused, and no
    refused try (spent, unknown, or empty) moves recovery_codes_left."""
    client, store, user = site["client"], site["store"], site["user"]
    response = client.post("/api/settings/recovery-codes", headers=headers(),
                           json={"password": PASSWORD, "code": code(site["clock"])})
    assert response.status_code == 200, response.text
    codes = response.json()["recovery_codes"]
    assert codes_left(site) == 10
    unknown = sec.new_recovery_codes(1)[0]
    while unknown in codes:                     # a well-formed code that was never issued
        unknown = sec.new_recovery_codes(1)[0]
    assert store.use_recovery_code(user.id, sec.recovery_digest(unknown)) is False
    assert store.use_recovery_code(user.id, sec.recovery_digest("")) is False
    assert codes_left(site) == 10
    assert store.use_recovery_code(user.id, sec.recovery_digest(codes[0])) is True
    assert codes_left(site) == 9
    assert store.use_recovery_code(user.id, sec.recovery_digest(codes[0])) is False
    sloppy_spent = codes[0].lower().replace("-", "")
    assert store.use_recovery_code(user.id, sec.recovery_digest(sloppy_spent)) is False
    assert codes_left(site) == 9                # normalization cannot resurrect a spent code
    assert store.use_recovery_code(user.id, sec.recovery_digest(codes[1].lower())) is True
    assert codes_left(site) == 8


def test_recovery_codes_are_scoped_to_their_account(site):
    """A code spends only against its own account: presenting account A's
    code for account B is refused and decrements neither side."""
    store, user = site["store"], site["user"]
    other_id = store.create_user("other", sec.hash_password(PASSWORD),
                                 site["ctx"].sealer.seal(SECRET))
    mine = sec.new_recovery_codes(8)
    theirs = sec.new_recovery_codes(10)
    store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in mine])
    store.replace_recovery_codes(other_id, [sec.recovery_digest(c) for c in theirs])
    assert store.use_recovery_code(other_id, sec.recovery_digest(mine[0])) is False
    assert store.use_recovery_code(user.id, sec.recovery_digest(theirs[0])) is False
    assert codes_left(site) == 8 and store.recovery_codes_left(other_id) == 10
    assert store.use_recovery_code(user.id, sec.recovery_digest(mine[0])) is True
    assert codes_left(site) == 7 and store.recovery_codes_left(other_id) == 10


def test_new_recovery_codes_never_repeats_a_code_within_a_set(monkeypatch):
    """One-time rests on each code in a set being distinct: if generation
    repeated a code, its two stored digests would let the same code sign
    in twice. Force the repeat deterministically (the random source
    yields the same code twice in a row) and lock that the set still
    comes out with distinct codes — and distinct digests."""
    calls = {"n": 0}

    def repeating_choice(seq):
        block = calls["n"] // 12
        calls["n"] += 1
        return seq[0 if block < 2 else block - 1]   # code A, code A again, then B, C, ...

    monkeypatch.setattr(sec.token_secrets, "choice", repeating_choice)
    codes = sec.new_recovery_codes(3)
    assert len(set(codes)) == 3, codes
    assert len({sec.recovery_digest(c) for c in codes}) == 3
    monkeypatch.undo()
    for _ in range(50):                              # and in ordinary random use
        batch = sec.new_recovery_codes()
        assert len(set(batch)) == len(batch) == sec.RECOVERY_COUNT


# ------------------------------------------------------------------ recovery-code spend atomicity + revocation (r6-fix)
def test_recovery_spend_racing_regeneration_never_burns_new_codes(site):
    """r6-review 2.1 (SQLite rowid reuse): spending a code must be one
    atomic UPDATE keyed on the digest, never SELECT-id-then-UPDATE-id.
    After a regeneration the retired code is refused and the new set is
    whole (left=10, every new code spendable) — sequentially, and under
    a barrier-synchronised spend-vs-replace race repeated 30 rounds."""
    store, user = site["store"], site["user"]
    old = sec.new_recovery_codes()
    store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in old])
    fresh = sec.new_recovery_codes()
    store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in fresh])
    assert store.use_recovery_code(user.id, sec.recovery_digest(old[0])) is False
    assert codes_left(site) == 10
    assert all(store.use_recovery_code(user.id, sec.recovery_digest(c)) for c in fresh)
    for _round in range(30):
        current = sec.new_recovery_codes()
        store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in current])
        nxt = sec.new_recovery_codes()
        barrier = threading.Barrier(2)

        def spend():
            barrier.wait()
            store.use_recovery_code(user.id, sec.recovery_digest(current[0]))

        def replace():
            barrier.wait()
            store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in nxt])

        threads = [threading.Thread(target=spend), threading.Thread(target=replace)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        # Whichever side won, the new set is intact: the retired code is
        # dead and no new code was burned by a spend aimed at the old set.
        assert store.recovery_codes_left(user.id) == 10
        assert store.use_recovery_code(user.id, sec.recovery_digest(current[0])) is False
        assert all(store.use_recovery_code(user.id, sec.recovery_digest(c)) for c in nxt)


def test_recovery_code_concurrent_spends_succeed_once(site):
    """Four simultaneous spends of the same code: exactly one succeeds."""
    store, user = site["store"], site["user"]
    codes = sec.new_recovery_codes()
    store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in codes])
    barrier = threading.Barrier(4)
    outcomes: list[bool] = []

    def spend():
        barrier.wait()
        outcomes.append(store.use_recovery_code(user.id, sec.recovery_digest(codes[0])))

    threads = [threading.Thread(target=spend) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert sorted(outcomes) == [False, False, False, True]
    assert store.recovery_codes_left(user.id) == 9


def test_recovery_duplicate_hash_spends_once_and_unique_holds(site):
    """Defense in depth (r6-review 2.3): even a duplicated digest handed
    straight to the store spends exactly once, and the table itself
    refuses a second row for the same (user, digest)."""
    from sqlalchemy import insert
    from sqlalchemy.exc import IntegrityError

    from poc.kaggle_worker.web.db import recovery_codes

    store, user = site["store"], site["user"]
    digest = sec.recovery_digest(sec.new_recovery_codes(1)[0])
    store.replace_recovery_codes(user.id, [digest, digest])
    assert store.recovery_codes_left(user.id) == 1
    assert store.use_recovery_code(user.id, digest) is True
    assert store.use_recovery_code(user.id, digest) is False
    with pytest.raises(IntegrityError):
        with store.engine.begin() as conn:
            conn.execute(insert(recovery_codes).values(
                user_id=user.id, code_hash=digest, created_at=NOW, used_at=None))


def test_recovery_replace_with_no_codes_clears_set(site):
    """Replacing with an empty set clears the old one instead of crashing
    on an empty executemany INSERT (r6-review 2.4)."""
    store, user = site["store"], site["user"]
    codes = sec.new_recovery_codes()
    store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in codes])
    store.replace_recovery_codes(user.id, [])
    assert codes_left(site) == 0
    assert store.use_recovery_code(user.id, sec.recovery_digest(codes[0])) is False


def test_recovery_unique_migration_on_old_database_with_data(tmp_path):
    """A pre-fix v2 database (no UNIQUE, duplicate digests already stored,
    one pair spent+unspent) migrates safely: duplicates collapse keeping
    the spent row (a spent code stays spent), live codes keep working,
    the unique guarantee holds afterwards, and re-running migrate — even
    after environments stamped version 3 — keeps it."""
    from sqlalchemy import Column, Float, Integer, MetaData, String, Table, Text, insert
    from sqlalchemy.exc import IntegrityError

    from poc.kaggle_worker.web.db import recovery_codes

    engine = connect(sqlite_url(tmp_path / "old.sqlite3"))
    old_meta = MetaData()
    old_users = Table("users", old_meta, Column("id", Integer, primary_key=True),
                      Column("username", String(64), unique=True, nullable=False),
                      Column("password_hash", Text, nullable=False),
                      Column("totp_secret", Text, nullable=False), Column("totp_pending", Text),
                      Column("totp_last", Integer, nullable=False, default=0),
                      Column("failed", Integer, nullable=False, default=0),
                      Column("locked_until", Float, nullable=False, default=0.0),
                      Column("created_at", Float, nullable=False),
                      Column("password_changed_at", Float, nullable=False))
    old_codes = Table("recovery_codes", old_meta, Column("id", Integer, primary_key=True),
                      Column("user_id", Integer, nullable=False),
                      Column("code_hash", String(64), nullable=False),
                      Column("created_at", Float, nullable=False), Column("used_at", Float))
    old_version = Table("schema_version", old_meta, Column("version", Integer, nullable=False))
    Table("repos", old_meta, Column("id", Integer, primary_key=True),
          Column("name", String(100), unique=True, nullable=False),
          Column("path", Text, nullable=False), Column("url", Text, nullable=False, default=""),
          Column("description", Text, nullable=False, default=""),
          Column("created_at", Float, nullable=False))
    old_meta.create_all(engine)
    hashes = [sec.recovery_digest(c) for c in sec.new_recovery_codes(4)]
    with engine.begin() as conn:
        uid = conn.execute(insert(old_users).values(
            username="han", password_hash="x", totp_secret="x", totp_last=0, failed=0,
            locked_until=0.0, created_at=1.0, password_changed_at=1.0)).inserted_primary_key[0]
        conn.execute(insert(old_version).values(version=2))
        conn.execute(insert(old_codes), [
            {"user_id": uid, "code_hash": hashes[0], "created_at": 1.0, "used_at": None},
            {"user_id": uid, "code_hash": hashes[1], "created_at": 1.0, "used_at": 5.0},
            {"user_id": uid, "code_hash": hashes[1], "created_at": 1.0, "used_at": None},
            {"user_id": uid, "code_hash": hashes[2], "created_at": 1.0, "used_at": None},
            {"user_id": uid, "code_hash": hashes[2], "created_at": 1.0, "used_at": None},
            {"user_id": uid, "code_hash": hashes[3], "created_at": 1.0, "used_at": 6.0},
        ])
    store = Store(engine, clock=lambda: NOW)
    store.migrate()
    assert store.recovery_codes_left(uid) == 2          # hashes[0] + one hashes[2]
    assert store.use_recovery_code(uid, hashes[1]) is False   # spent twin wins: stays spent
    assert store.use_recovery_code(uid, hashes[0]) is True
    assert store.use_recovery_code(uid, hashes[0]) is False
    assert store.use_recovery_code(uid, hashes[2]) is True
    assert store.use_recovery_code(uid, hashes[2]) is False
    assert store.use_recovery_code(uid, hashes[3]) is False
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(insert(recovery_codes).values(
                user_id=uid, code_hash=hashes[0], created_at=2.0, used_at=None))
    store.migrate()                                     # idempotent
    with engine.begin() as conn:                        # environments stamps v3...
        conn.execute(old_version.update().values(version=3))
    store.migrate()                                     # ...and the guarantee survives
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(insert(recovery_codes).values(
                user_id=uid, code_hash=hashes[1], created_at=3.0, used_at=None))


def test_new_recovery_codes_degenerate_rng_raises_instead_of_hanging(monkeypatch):
    """r6-review 2.5: a degenerate random source (choice always returns
    the same character) must fail closed with a clear error in finite
    time, not spin the de-duplication loop forever."""
    monkeypatch.setattr(sec.token_secrets, "choice", lambda seq: seq[0])
    started = time.time()
    with pytest.raises(RuntimeError, match="degenerate"):
        sec.new_recovery_codes(3)
    assert time.time() - started < 5
    monkeypatch.undo()
    assert sec.new_recovery_codes(0) == [] and sec.new_recovery_codes(-2) == []


def test_recovery_regeneration_closes_sessions_and_audits_count(site):
    """r6-review 2.2 at the router: regenerating retires the sessions the
    old set may have opened and audits how many were closed. (The fake
    auth here carries no session id, so every stored session closes; the
    keep-the-caller case is locked over real HTTP in test_web.py.)"""
    store, user, client = site["store"], site["user"], site["client"]
    store.add_session("sid-a", user.id, "csrf-a", "127.0.0.1", "test")
    store.add_session("sid-b", user.id, "csrf-b", "127.0.0.1", "test")
    response = client.post("/api/settings/recovery-codes", headers=headers(),
                           json={"password": PASSWORD, "code": code(site["clock"])})
    assert response.status_code == 200, response.text
    assert response.json()["other_sessions_closed"] == 2
    assert store.list_sessions(user.id) == []
    regenerated = [detail for (action, _t, _o, detail) in site["audit"]
                   if action == "recovery_codes_regenerated"]
    assert regenerated == [{"count": 10, "other_sessions_closed": 2}]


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


# ------------------------------------------------------------------ system-wide limits (P0-5, option (a))
def test_limits_list_includes_system_defaults_and_null_progress(site):
    """Fresh state: no system caps yet (nulls, warn 80%), no spend, no GPU
    use — the two progress bars stay empty (percentages null, not 0%)."""
    payload = site["client"].get("/api/settings/limits", headers=headers()).json()
    assert payload["system"] == {"daily_usd": None, "monthly_usd": None,
                                 "kaggle_quota_hours": None, "warn_pct": 80.0,
                                 "corrupt": False}
    assert payload["progress"] == {"spend_month_usd": 0.0, "monthly_cap_usd": None,
                                   "spend_month_pct": None, "kaggle_used_hours": 0.0,
                                   "kaggle_quota_hours": None, "kaggle_pct_used": None,
                                   "warn_pct": 80.0, "at_warn": False}


def test_limits_system_update_round_trips_merges_and_clears(site):
    client, path = site["client"], site["path"]
    limits_file = path / "settings-limits.json"
    response = client.put("/api/settings/limits", headers=headers(), json={"system": {
        "daily_usd": 10, "monthly_usd": 150, "kaggle_quota_hours": 30, "warn_pct": 80}})
    assert response.status_code == 200, response.text
    assert response.json()["updated"] == []
    assert response.json()["backup"] is None          # first save: no previous version
    assert response.json()["system"] == {"daily_usd": 10.0, "monthly_usd": 150.0,
                                         "kaggle_quota_hours": 30.0, "warn_pct": 80.0,
                                         "corrupt": False}
    assert "gateway chưa áp dụng trần toàn hệ" in response.json()["note"]
    assert json.loads(limits_file.read_text(encoding="utf-8")) == {
        "daily_usd": 10.0, "monthly_usd": 150.0, "kaggle_quota_hours": 30.0, "warn_pct": 80.0}
    # A re-save of identical values does not rewrite the file (no churn).
    assert client.put("/api/settings/limits", headers=headers(), json={"system": {
        "daily_usd": 10, "monthly_usd": 150, "kaggle_quota_hours": 30,
        "warn_pct": 80}}).status_code == 200
    assert json.loads(limits_file.read_text(encoding="utf-8"))["monthly_usd"] == 150.0
    assert not (path / "settings-limits.json.bak").exists()
    # A partial update merges: only the fields present change.
    assert client.put("/api/settings/limits", headers=headers(), json={"system": {
        "monthly_usd": 200}}).status_code == 200
    assert client.get("/api/settings/limits", headers=headers()).json()["system"] == {
        "daily_usd": 10.0, "monthly_usd": 200.0, "kaggle_quota_hours": 30.0,
        "warn_pct": 80.0, "corrupt": False}
    backup = path / "settings-limits.json.bak"
    assert backup.is_file() and json.loads(backup.read_text(encoding="utf-8"))["monthly_usd"] == 150.0
    # Null clears a cap; null warn_pct resets it to the 80% default.
    assert client.put("/api/settings/limits", headers=headers(), json={"system": {
        "daily_usd": None, "warn_pct": None}}).status_code == 200
    system = client.get("/api/settings/limits", headers=headers()).json()["system"]
    assert system["daily_usd"] is None and system["warn_pct"] == 80.0
    assert system["monthly_usd"] == 200.0               # untouched fields survive
    # No secret material anywhere in the round trip.
    assert "w" * 32 not in response.text and "KGAT_secret" not in response.text
    assert "test-api-key" not in response.text


def test_limits_system_update_rejects_bad_values_and_writes_nothing(site):
    client, path = site["client"], site["path"]
    cases = [
        {},
        {"system": {"daily_usd": -1}},
        {"system": {"monthly_usd": -0.5}},
        {"system": {"kaggle_quota_hours": 0}},
        {"system": {"kaggle_quota_hours": 200}},
        {"system": {"kaggle_quota_hours": "nhiều"}},
        {"system": {"warn_pct": 101}},
        {"system": {"warn_pct": "nhiều"}},
        {"system": {"surprise": 1}},
        {"system": "nhiều"},
        {"surprise": 1},
        # A bad system patch must not leave the providers half-updated.
        {"providers": [{"id": "deepseek", "daily_usd": 99}], "system": {"monthly_usd": -1}},
    ]
    for body in cases:
        response = client.put("/api/settings/limits", headers=headers(), json=body)
        assert response.status_code == 400, (body, response.status_code, response.text)
    assert not (path / "settings-limits.json").exists()
    relay = next(p for p in site["ctx"].config().providers if p.id == "deepseek")
    assert relay.relay.daily_cap == 5                  # the fixture's 5, not the rejected 99


def test_limits_progress_reports_month_spend_and_week_quota(site):
    """Progress comes from the live ledger + journal, with the same windows
    the Monitor page uses: UTC month for spend, last 7 days for GPU hours.
    Records outside the window (and records of other workers) do not count."""
    client, path, now = site["client"], site["path"], NOW
    journal_dir = path / "journal"
    journal_dir.mkdir(exist_ok=True)
    (journal_dir / "spend.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"worker": "deepseek", "usd": 120.0, "ts": now - 3600},        # this month
        {"worker": "deepseek", "usd": 999.0, "ts": now - 30 * 86400},  # last month: excluded
        {"worker": "kaggle-han", "usd": 50.0, "ts": now - 3600},       # not a relay worker: excluded
    ]) + "\n", encoding="utf-8")
    (journal_dir / "gateway.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"worker": "kaggle-han", "ts": now - 3600, "run_s": 8.5 * 3600},   # this week: 8.5 h
        {"worker": "kaggle-han", "ts": now - 8 * 86400, "run_s": 3600},    # 8 days ago: excluded
        {"worker": "deepseek", "ts": now - 3600, "run_s": 7200},           # not Kaggle: excluded
    ]) + "\n", encoding="utf-8")
    assert client.put("/api/settings/limits", headers=headers(), json={"system": {
        "daily_usd": 10, "monthly_usd": 150, "kaggle_quota_hours": 30,
        "warn_pct": 80}}).status_code == 200
    payload = client.get("/api/settings/limits", headers=headers()).json()
    assert payload["progress"] == {"spend_month_usd": 120.0, "monthly_cap_usd": 150.0,
                                   "spend_month_pct": 80.0, "kaggle_used_hours": 8.5,
                                   "kaggle_quota_hours": 30.0, "kaggle_pct_used": 28.3,
                                   "warn_pct": 80.0, "at_warn": True}
    assert "w" * 32 not in client.get("/api/settings/limits", headers=headers()).text
    assert "KGAT_secret" not in client.get("/api/settings/limits", headers=headers()).text


def test_limits_system_file_is_not_config_and_survives_reload(site):
    """The system block lives in its own side file: config.yaml gains no
    new key, the per-worker caps are untouched, and a later GET re-reads
    the same values (the file, not memory, is the record)."""
    client, path = site["client"], site["path"]
    assert client.put("/api/settings/limits", headers=headers(), json={"system": {
        "daily_usd": 10, "monthly_usd": 150, "kaggle_quota_hours": 30}}).status_code == 200
    raw = json.loads((path / "config.json").read_text(encoding="utf-8"))
    assert "system" not in raw and "limits" not in raw
    assert client.get("/api/settings/limits", headers=headers()).json()["system"] == {
        "daily_usd": 10.0, "monthly_usd": 150.0, "kaggle_quota_hours": 30.0,
        "warn_pct": 80.0, "corrupt": False}
    relay = next(p for p in site["ctx"].config().providers if p.id == "deepseek")
    assert (relay.relay.daily_cap, relay.relay.monthly_cap) == (5, 50)


def test_limits_providers_and_system_update_together(site):
    client = site["client"]
    response = client.put("/api/settings/limits", headers=headers(), json={
        "providers": [{"id": "deepseek", "daily_usd": 10}],
        "system": {"monthly_usd": 150}})
    assert response.status_code == 200, response.text
    assert response.json()["updated"] == [{"id": "deepseek", "daily_usd": 10}]
    assert response.json()["system"]["monthly_usd"] == 150.0
    assert "khởi động lại" in response.json()["note"]
    assert "toàn hệ" in response.json()["note"]
    relay = next(p for p in site["ctx"].config().providers if p.id == "deepseek")
    assert relay.relay.daily_cap == 10 and relay.relay.monthly_cap == 50


def test_limits_corrupt_system_file_reads_as_defaults_and_save_repairs_it(site):
    client, path = site["client"], site["path"]
    (path / "settings-limits.json").write_text("not json{{{", encoding="utf-8")
    payload = client.get("/api/settings/limits", headers=headers()).json()
    assert payload["system"]["corrupt"] is True
    assert payload["system"]["monthly_usd"] is None and payload["system"]["warn_pct"] == 80.0
    assert payload["providers"][0]["id"] == "kaggle-han"   # the page still works
    # A PUT that changes nothing (values identical to the defaults) writes
    # nothing, so the file stays corrupt — and the PUT response must say so
    # instead of hard-coding corrupt: false (rev N1).
    response = client.put("/api/settings/limits", headers=headers(), json={"system": {
        "warn_pct": 80}})
    assert response.status_code == 200, response.text
    assert response.json()["system"]["corrupt"] is True
    assert client.get("/api/settings/limits", headers=headers()).json()["system"]["corrupt"] is True
    assert client.put("/api/settings/limits", headers=headers(), json={"system": {
        "daily_usd": 10}}).status_code == 200
    assert client.get("/api/settings/limits", headers=headers()).json()["system"] == {
        "daily_usd": 10.0, "monthly_usd": None, "kaggle_quota_hours": None,
        "warn_pct": 80.0, "corrupt": False}
