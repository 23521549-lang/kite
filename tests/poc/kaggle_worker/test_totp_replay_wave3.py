"""Wave 3 (lane cổng máy): a TOTP code signs in exactly once over HTTP.

Design under test (poc/kaggle_worker/web/security.py:verify_totp + app.py login):
``verify_totp`` refuses any counter at or before ``last_counter`` and login stores
the matched counter as ``totp_last`` — so the same 6-digit code, replayed inside
its 30 s window, must fail the second sign-in. A fresh code (clock advanced past
the window) must still work, proving the failure is replay protection, not a lockout.
Runs on the temp-DB ``site`` fixture from test_web.py; touches no real/demo DB.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from poc.kaggle_worker.web import security as sec  # noqa: E402
from tests.poc.kaggle_worker.test_web import PASSWORD, SECRET, site  # noqa: E402,F401

__all__ = ["site"]


def _login(site, code):
    return site["client"].post(
        "/api/auth/login",
        json={"username": "han", "password": PASSWORD, "code": code},
    )


def test_same_totp_code_cannot_sign_in_twice(site):
    now = site["clock"]["now"]
    code = sec.totp_now(SECRET, now)

    first = _login(site, code)
    assert first.status_code == 200, first.text
    assert first.json()["username"] == "han"

    user = site["store"].user_by_name("han")
    assert user.totp_last == int(now // 30)

    second = _login(site, code)
    assert second.status_code == 401, second.text

    site["clock"]["now"] = now + 31
    fresh = sec.totp_now(SECRET, site["clock"]["now"])
    assert fresh != code
    third = _login(site, fresh)
    assert third.status_code == 200, third.text
