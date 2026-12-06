"""Trang Cài đặt (lane TEST, chương trình code thật UI Kite): đổi mật khẩu, 2FA + mã khôi phục,
ntfy + ngưỡng gần trần, khởi động lại gateway, sao lưu config (secret đã redact), trần
ngày/tháng/quota — và e2e tối thiểu của chính trang này.

Mọi test dùng tài khoản + secret giả trong thư mục tạm, không chạm dữ liệu thật, không gọi
mạng thật (ntfy được chặn bằng fake opener / monkeypatch). Mỗi test có fixture riêng nên
chạy lại được từ đầu.

Hai điểm ghi đúng hành vi thật của code (không phải giả thuyết của đề bài):
- Mã khôi phục: ``security.RECOVERY_COUNT`` = 10 ở cả hai đường (xác nhận TOTP lần đầu và
  tạo lại ở Cài đặt, quyết Thuận 02/12); test khóa đúng số 10.
- Web không có route tắt 2FA đang hoạt động: chỉ có begin/confirm (đổi) và cancel (xóa khóa
  chờ của vòng xoay chưa xác nhận — khóa đang hoạt động không bị chạm); tắt/reset chỉ có ở CLI
  ``kite web admin --reset``. Test khóa lại rằng không tồn tại route tắt 2FA, kèm khẳng định
  hành vi chứng minh cancel không tắt được 2FA đang hoạt động.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
import socket
import threading
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.config import ConfigError, validate_config  # noqa: E402
from poc.kaggle_worker import notify as notify_mod  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps  # noqa: E402

NTFY_TOPIC_URL = "https://ntfy.sh/kite-test-topic-xyz"
KAGGLE_TOKEN = "KGAT_secret"          # raw_config ghi sẵn vào file secret kaggle_api_token
WORKER_TOKEN = "w" * 32               # token worker kaggle-han, ghi vào file secret riêng
NEW_PASSWORD = "mat-khau-moi-rat-dai"
RECOVERY_RE = re.compile(r"^[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")
# Các mục trang Cài đặt theo spec demo đã duyệt (xem đầu web/src/pages/Settings.tsx):
#   (1) Tài khoản — (2) Giao diện — (3) Thông báo — (4) Hệ thống — (5) Giới hạn & Chi phí.
# Mục Giao diện (VI/EN + sáng/tối) chuyển từ panel trái vào đây (Điểm 4, 03/12/2026).
# Dòng phụ mục Tài khoản chỉ hiện đúng username từ /api/auth/me ("han") — Me không có
# trường role nên không còn "han · chủ máy"; mục con đổi app xác thực trong Tài khoản
# mang nút "Đổi app xác thực" (khóa i18n settings.totp.rotate) ở trạng thái TOTP đã bật.
SETTINGS_SECTIONS = ("Tài khoản", "han", "Giao diện", "Thông báo", "Hệ thống", "Giới hạn & Chi phí")
# Trong bundle đã build, tiêu đề Tài khoản chỉ có dạng mẫu `Tài khoản${...}` (tên người dùng
# được nội suy lúc chạy) nên kiểm chuỗi "Tài khoản"; các mục còn lại là chuỗi cố định
# ("Giao diện" nằm trong chunk i18n vi). Mốc mục con 2FA là chữ nút hiển thị thật
# "Đổi app xác thực" (settings.totp.rotate) — mốc cũ "Đổi app 2FA" chỉ còn là tiêu đề
# nhánh chưa bật (settings.totp.title) nên không chứng minh được luồng đổi app khi đã bật.
BUNDLE_SECTIONS = ("Tài khoản", "Đổi app xác thực", "Giao diện", "Thông báo", "Hệ thống", "Giới hạn & Chi phí")
ROOT = Path(__file__).resolve().parents[3]


class FakeRestart:
    """Ghi lại lần khởi động lại dịch vụ mà route /api/system/restart yêu cầu."""

    def __init__(self):
        self.calls: list[list[str]] = []

    async def __call__(self, services: list[str]) -> dict:
        self.calls.append(list(services))
        return {"ok": True, "services": list(services)}


def make_site(tmp_path: Path, *, notify: bool = True, restart: FakeRestart | None = None) -> dict:
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text(WORKER_TOKEN + "\n")
    if notify:
        (tmp_path / "secrets" / "ntfy_topic").write_text(NTFY_TOPIC_URL + "\n")
        raw["notify"] = {"ntfy": f"file:{tmp_path / 'secrets' / 'ntfy_topic'}", "near_cap_pct": 80}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway = FakeOps(), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05, restart=restart)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway,
            "clock": clock, "path": tmp_path, "config": config_path, "restart": restart}


@pytest.fixture
def site(tmp_path):
    return make_site(tmp_path, restart=FakeRestart())


@pytest.fixture
def site_no_ntfy(tmp_path):
    return make_site(tmp_path, notify=False, restart=FakeRestart())


def fresh_code(site: dict, secret: str = SECRET) -> str:
    """Mã TOTP chưa dùng: tiến đồng hồ 31 s rồi mới tính (mã cũ đã bị totp_last chặn)."""
    site["clock"]["now"] += 31
    return sec.totp_code(secret, int(site["clock"]["now"] // 30))


def login(site: dict, *, password: str = PASSWORD, code: str | None = None,
          client: TestClient | None = None):
    client = client or site["client"]
    return client.post("/api/auth/login", json={"username": "han", "password": password,
                                               "code": code if code is not None
                                               else sec.totp_code(SECRET, int(site["clock"]["now"] // 30))})


def signed_in(site: dict) -> dict:
    response = login(site, code=fresh_code(site))
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def rotate_totp(site: dict, headers: dict, *, secret: str = SECRET) -> tuple[str, list[str]]:
    """Đổi 2FA qua begin/confirm; trả về (secret mới, mã khôi phục mới)."""
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                               json={"password": PASSWORD, "code": fresh_code(site, secret)})
    assert begin.status_code == 200, begin.text
    new_secret = begin.json()["secret"]
    assert begin.json()["uri"].startswith("otpauth://totp/Kite:han?secret=")
    confirm = site["client"].post("/api/auth/totp/confirm", headers=headers,
                                 json={"code": fresh_code(site, new_secret)})
    assert confirm.status_code == 200, confirm.text
    return new_secret, confirm.json()["recovery_codes"]


def audit_actions(site: dict) -> list[tuple]:
    return [(r["action"], r["ok"]) for r in site["store"].audit_rows()]


# ------------------------------------------------------------------ đổi mật khẩu
def test_password_change_wrong_current_password_is_rejected(site):
    headers = signed_in(site)
    bad = site["client"].post("/api/auth/password", headers=headers,
                             json={"current": "sai-mat-khau", "new": NEW_PASSWORD,
                                   "code": fresh_code(site)})
    assert bad.status_code == 403
    assert login(site, code=fresh_code(site)).status_code == 200     # mật khẩu cũ vẫn dùng được


def test_password_change_wrong_totp_code_is_rejected(site):
    headers = signed_in(site)
    bad = site["client"].post("/api/auth/password", headers=headers,
                             json={"current": PASSWORD, "new": NEW_PASSWORD, "code": "000000"})
    assert bad.status_code == 403
    assert login(site, code=fresh_code(site)).status_code == 200


def test_password_change_weak_new_password_is_rejected(site):
    headers = signed_in(site)
    for weak in ("ngan", "aaaaaaaaaaaaaaaa", "abcabcabcabc"):
        site["clock"]["now"] += 31
        response = site["client"].post("/api/auth/password", headers=headers,
                                      json={"current": PASSWORD, "new": weak,
                                            "code": sec.totp_code(SECRET, int(site["clock"]["now"] // 30))})
        assert response.status_code == 400, weak
    assert login(site, code=fresh_code(site)).status_code == 200


def test_password_change_rehashes_argon2_and_closes_other_sessions(site):
    headers = signed_in(site)
    other = TestClient(site["client"].app, base_url="https://testserver")
    assert login(site, client=other, code=fresh_code(site)).status_code == 200
    ok = site["client"].post("/api/auth/password", headers=headers,
                            json={"current": PASSWORD, "new": NEW_PASSWORD, "code": fresh_code(site)})
    assert ok.status_code == 200 and ok.json()["other_sessions_closed"] == 1
    user = site["store"].user_by_name("han")
    assert user.password_hash.startswith("$argon2id$")              # hash argon2, không phải plaintext
    assert NEW_PASSWORD not in user.password_hash
    assert sec.verify_password(user.password_hash, NEW_PASSWORD)
    assert not sec.verify_password(user.password_hash, PASSWORD)
    assert login(site, password=PASSWORD, code=fresh_code(site)).status_code == 401   # mật khẩu cũ chết
    assert login(site, password=NEW_PASSWORD, code=fresh_code(site)).status_code == 200
    assert other.get("/api/auth/me").status_code == 401              # trình duyệt khác bị đăng xuất
    assert ("password_changed", True) in audit_actions(site)


# ------------------------------------------------------------------ TOTP + mã khôi phục
def test_totp_begin_needs_password_and_code(site):
    headers = signed_in(site)
    wrong_password = site["client"].post("/api/auth/totp/begin", headers=headers,
                                        json={"password": "sai", "code": fresh_code(site)})
    assert wrong_password.status_code == 403
    wrong_code = site["client"].post("/api/auth/totp/begin", headers=headers,
                                    json={"password": PASSWORD, "code": "000000"})
    assert wrong_code.status_code == 403
    user = site["store"].user_by_name("han")
    assert not user.totp_pending                                        # chưa bắt đầu đổi thì không có khóa chờ


def test_totp_confirm_wrong_code_is_rejected_and_pending_survives(site):
    headers = signed_in(site)
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                               json={"password": PASSWORD, "code": fresh_code(site)})
    assert begin.status_code == 200
    bad = site["client"].post("/api/auth/totp/confirm", headers=headers, json={"code": "000000"})
    assert bad.status_code == 400
    assert site["store"].user_by_name("han").totp_pending             # sai mã thì vẫn được thử lại


def test_totp_rotation_issues_recovery_codes_and_retires_old_secret(site):
    headers = signed_in(site)
    new_secret, codes = rotate_totp(site, headers)
    assert len(codes) == sec.RECOVERY_COUNT == 10
    assert len(set(codes)) == len(codes)                              # không trùng nhau
    assert all(RECOVERY_RE.fullmatch(c) for c in codes)               # dạng XXXX-XXXX-XXXX, không 0/O/1/I/L
    assert login(site, code=sec.totp_code(SECRET, int(site["clock"]["now"] // 30))).status_code == 401
    assert login(site, code=fresh_code(site, new_secret)).status_code == 200   # khóa mới đăng nhập được
    user = site["store"].user_by_name("han")
    assert site["ctx"].sealer.unseal(user.totp_secret) == new_secret
    assert not user.totp_pending
    assert ("totp_changed", True) in audit_actions(site)


def test_recovery_code_works_once_then_is_spent(site):
    headers = signed_in(site)
    _new_secret, codes = rotate_totp(site, headers)
    user_id = site["store"].user_by_name("han").id
    assert site["store"].recovery_codes_left(user_id) == len(codes)
    first = login(site, code=codes[0])
    assert first.status_code == 200, first.text                       # mã khôi phục thay mã 2FA
    assert site["store"].recovery_codes_left(user_id) == len(codes) - 1
    site["clock"]["now"] += 31
    second = login(site, code=codes[0])
    assert second.status_code == 401                                 # dùng lần hai thì chết
    assert login(site, code=codes[1]).status_code == 200             # mã khác vẫn còn hiệu lực


def test_second_rotation_retires_first_recovery_codes(site):
    headers = signed_in(site)
    _secret1, codes1 = rotate_totp(site, headers)
    _secret2, codes2 = rotate_totp(site, headers, secret=_secret1)
    assert set(codes1).isdisjoint(codes2)
    assert login(site, code=codes1[0]).status_code == 401             # mã cũ theo khóa cũ cũng chết
    assert login(site, code=codes2[0]).status_code == 200


def test_no_totp_disable_route_exists_only_cli_reset_can_replace_2fa(site):
    """Web không có endpoint tắt 2FA đang hoạt động: begin/confirm/cancel là toàn bộ API 2FA,
    và cancel chỉ xóa khóa chờ của vòng xoay chưa xác nhận (khóa đang hoạt động không bị
    chạm — chứng minh bằng hành vi ngay dưới đây, không chỉ bằng danh sách route).
    Tắt/reset 2FA chỉ có ở CLI ``kite web admin --reset`` trên máy (poc/kaggle_worker/cli.py)."""
    paths = {getattr(route, "path", "") for route in site["client"].app.routes}
    totp_paths = sorted(p for p in paths if "totp" in p)
    assert totp_paths == ["/api/auth/totp/begin", "/api/auth/totp/cancel", "/api/auth/totp/confirm"]
    assert not any("disable" in p or "delete" in p or "off" in p for p in totp_paths)
    # Cancel khi không có vòng xoay nào đang chờ: thành công nhưng không tắt được gì —
    # khóa đang hoạt động còn nguyên và vẫn đăng nhập được bằng mã của app cũ.
    headers = signed_in(site)
    active_before = site["store"].user_by_name("han").totp_secret
    cancelled = site["client"].post("/api/auth/totp/cancel", headers=headers)
    assert cancelled.status_code == 200 and cancelled.json() == {"ok": True, "cancelled": False}
    assert site["store"].user_by_name("han").totp_secret == active_before
    assert login(site, code=fresh_code(site)).status_code == 200


def test_totp_cancel_clears_only_the_pending_key_and_old_app_keeps_working(site):
    """Begin rồi cancel: khóa chờ bị xóa, khóa đang hoạt động còn nguyên, app cũ vẫn
    đăng nhập được, và khóa đã hủy không confirm/đăng nhập được nữa."""
    headers = signed_in(site)
    active_before = site["store"].user_by_name("han").totp_secret
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                               json={"password": PASSWORD, "code": fresh_code(site)})
    assert begin.status_code == 200, begin.text
    pending_secret = begin.json()["secret"]
    cancelled = site["client"].post("/api/auth/totp/cancel", headers=headers)
    assert cancelled.status_code == 200 and cancelled.json() == {"ok": True, "cancelled": True}
    user = site["store"].user_by_name("han")
    assert not user.totp_pending
    assert user.totp_secret == active_before                            # khóa hoạt động không bị chạm
    assert site["ctx"].sealer.unseal(user.totp_secret) == SECRET
    confirm = site["client"].post("/api/auth/totp/confirm", headers=headers,
                                 json={"code": fresh_code(site, pending_secret)})
    assert confirm.status_code == 400                                   # khóa đã hủy không confirm được
    assert login(site, code=fresh_code(site)).status_code == 200        # app cũ vẫn đăng nhập được
    assert login(site, code=fresh_code(site, pending_secret)).status_code == 401
    assert ("totp_cancel", True) in audit_actions(site)


def test_totp_cancel_needs_a_session_and_csrf(site):
    """Cancel không có phiên bị 401, có phiên nhưng thiếu CSRF bị 403 — và khóa chờ
    vẫn còn nguyên sau cả hai lần tấn công."""
    headers = signed_in(site)
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                               json={"password": PASSWORD, "code": fresh_code(site)})
    assert begin.status_code == 200, begin.text
    anon = TestClient(site["client"].app, base_url="https://testserver")
    assert anon.post("/api/auth/totp/cancel").status_code == 401
    assert site["client"].post("/api/auth/totp/cancel").status_code == 403   # có cookie, thiếu CSRF
    assert site["store"].user_by_name("han").totp_pending              # khóa chờ sống sót
    cancelled = site["client"].post("/api/auth/totp/cancel", headers=headers)
    assert cancelled.status_code == 200 and cancelled.json()["cancelled"] is True


def test_totp_cancel_is_idempotent(site):
    """Cancel hai lần liên tiếp: lần đầu xóa khóa chờ, lần hai là no-op thành công;
    khóa đang hoạt động không đổi và vẫn đăng nhập được."""
    headers = signed_in(site)
    active_before = site["store"].user_by_name("han").totp_secret
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                               json={"password": PASSWORD, "code": fresh_code(site)})
    assert begin.status_code == 200, begin.text
    first = site["client"].post("/api/auth/totp/cancel", headers=headers)
    second = site["client"].post("/api/auth/totp/cancel", headers=headers)
    assert first.status_code == 200 and first.json() == {"ok": True, "cancelled": True}
    assert second.status_code == 200 and second.json() == {"ok": True, "cancelled": False}
    user = site["store"].user_by_name("han")
    assert not user.totp_pending and user.totp_secret == active_before
    assert login(site, code=fresh_code(site)).status_code == 200


def test_totp_confirm_loses_to_a_cancel_that_lands_mid_confirmation(site, monkeypatch):
    """Đua confirm x cancel: cancel chen vào sau khi confirm đã kiểm mã nhưng trước khi
    ghi (mô phỏng bằng cách xóa khóa chờ đúng tại điểm sinh mã khôi phục) thì confirm
    phải thua — khóa đã hủy không bao giờ thành khóa hoạt động, mã khôi phục và phiên
    không bị chạm."""
    headers = signed_in(site)
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                               json={"password": PASSWORD, "code": fresh_code(site)})
    assert begin.status_code == 200, begin.text
    pending_secret = begin.json()["secret"]
    real_new_codes = sec.new_recovery_codes

    def cancel_mid_confirm(count=sec.RECOVERY_COUNT):
        user_id = site["store"].user_by_name("han").id
        site["store"].update_user(user_id, totp_pending=None)           # đúng thao tác của route cancel
        return real_new_codes(count)

    monkeypatch.setattr(sec, "new_recovery_codes", cancel_mid_confirm)
    confirm = site["client"].post("/api/auth/totp/confirm", headers=headers,
                                 json={"code": fresh_code(site, pending_secret)})
    assert confirm.status_code == 400, confirm.text
    user = site["store"].user_by_name("han")
    assert site["ctx"].sealer.unseal(user.totp_secret) == SECRET        # khóa cũ vẫn là khóa hoạt động
    assert not user.totp_pending
    assert site["store"].recovery_codes_left(user.id) == 0              # không cấp mã khôi phục mới
    assert site["client"].get("/api/auth/me").status_code == 200        # phiên không bị đá
    assert ("totp_changed", False) in audit_actions(site)
    assert login(site, code=fresh_code(site)).status_code == 200        # app cũ đăng nhập được


# ------------------------------------------------------------------ settings + ntfy
def test_settings_needs_login(site):
    assert site["client"].get("/api/settings").status_code == 401


def test_settings_reports_machine_without_leaking_secrets(site):
    headers = signed_in(site)
    response = site["client"].get("/api/settings", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["ntfy"] is True and body["gateway"]["host"] == "127.0.0.1"
    assert body["gateway"]["port"] == 8787                    # cổng mặc định khi config không đặt port
    assert set(body["version"]) >= {"commit"}
    assert body["state_dir"] == str(site["path"])
    assert "chat_preferences" in body
    blob = response.text
    for secret in (NTFY_TOPIC_URL, WORKER_TOKEN, KAGGLE_TOKEN):
        assert secret not in blob                                     # URL topic + key không lộ qua settings


def test_ntfy_test_sends_to_configured_topic(site, monkeypatch):
    headers = signed_in(site)
    sent: list[tuple] = []
    monkeypatch.setattr(notify_mod, "send",
                        lambda url, title, message, **_kw: sent.append((url, title, message)))
    response = site["client"].post("/api/settings/ntfy/test", headers=headers)
    assert response.status_code == 200 and response.json() == {"sent": True}
    assert sent == [(NTFY_TOPIC_URL, "Kite: thử thông báo", "Gửi từ trang web của Kite.")]
    assert ("ntfy_test", True) in audit_actions(site)


def test_ntfy_test_without_ntfy_config_is_400(site_no_ntfy):
    headers = signed_in(site_no_ntfy)
    assert site_no_ntfy["client"].get("/api/settings", headers=headers).json()["ntfy"] is False
    response = site_no_ntfy["client"].post("/api/settings/ntfy/test", headers=headers)
    assert response.status_code == 400 and "ntfy" in response.json()["error"]


def test_ntfy_threshold_near_cap_pct_is_validated(tmp_path):
    base = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    base["notify"] = {"near_cap_pct": 80}
    assert validate_config({**base, "notify": {"near_cap_pct": 50}}).notify.near_cap_pct == 50
    assert validate_config(base).notify.near_cap_pct == 80            # mặc định 80%
    # 0 hợp lệ (U10 vòng 3 phán xử: "cảnh báo ngay khi có chi", khoảng 0..100
    # gồm cả 0 — cùng luật với router/store/system.warn_pct).
    assert validate_config({**base, "notify": {"near_cap_pct": 0}}).notify.near_cap_pct == 0
    for bad in (-1, 101, "80", True):
        with pytest.raises(ConfigError):
            validate_config({**base, "notify": {"near_cap_pct": bad}})
    with pytest.raises(ConfigError):
        validate_config({**base, "notify": {"unknown_key": 1}})


def test_notify_send_posts_json_and_rejects_bad_urls():
    seen: list[tuple] = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def opener(request, timeout=10):
        seen.append((request.full_url, request.data, request.get_method()))
        return FakeResponse()

    notify_mod.send("https://ntfy.sh/kite-test-topic-xyz", "Kite: thử thông báo",
                    "Gửi từ trang web của Kite.", opener=opener)
    assert len(seen) == 1
    url, data, method = seen[0]
    assert (url, method) == ("https://ntfy.sh/", "POST")
    payload = json.loads(data)
    assert payload["topic"] == "kite-test-topic-xyz" and payload["title"] == "Kite: thử thông báo"
    for bad in ("not-a-url", "https://ntfy.sh/", "https://ntfy.sh/a/b", "ftp://ntfy.sh/topic"):
        with pytest.raises(ValueError):
            notify_mod.split_url(bad)


# ------------------------------------------------------------------ khởi động lại gateway
def test_restart_unknown_service_is_rejected(site):
    headers = signed_in(site)
    assert site["client"].post("/api/system/restart", headers=headers,
                              json={"services": ["kite-web"]}).status_code == 400
    assert site["client"].post("/api/system/restart", headers=headers,
                              json={"services": []}).status_code == 400
    assert site["restart"].calls == []


def test_restart_blocked_while_a_task_runs(site):
    # FakeOps.list_tasks luôn trả một task LEASED (chat-1) nên restart phải bị chặn.
    headers = signed_in(site)
    response = site["client"].post("/api/system/restart", headers=headers,
                                  json={"services": ["kite-gateway"]})
    assert response.status_code == 409 and "chat-1" in response.json()["error"]
    assert site["restart"].calls == []                                # chưa hề gọi restart thật


def test_restart_force_passes_running_task_and_is_audited(site):
    headers = signed_in(site)
    response = site["client"].post("/api/system/restart", headers=headers,
                                  json={"services": ["kite-gateway"], "force": True})
    assert response.status_code == 200 and response.json()["ok"] is True
    assert site["restart"].calls == [["kite-gateway"]]
    assert ("restart", True) in audit_actions(site)


def test_restart_without_restart_support_is_501(tmp_path):
    no_restart = make_site(tmp_path, restart=None)
    headers = signed_in(no_restart)
    response = no_restart["client"].post("/api/system/restart", headers=headers,
                                        json={"services": ["kite-gateway"], "force": True})
    assert response.status_code == 501


# ------------------------------------------------------------------ trần ngày/tháng/quota
def _add_relay_worker(site, headers, **extra):
    body = {"type": "openai", "id": "openrouter", "base_url": "https://openrouter.ai/api/v1",
            "models": ["gpt=openai/gpt-5-mini"], "api_key": "sk-very-secret",
            "price_in": 0.25, "price_out": 2, "daily_cap": 5, "monthly_cap": 50}
    body.update(extra)
    response = site["client"].post("/api/workers", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _relay_caps(site):
    raw = json.loads(site["config"].read_text())
    return raw["providers"][-1]["relay"]["caps"]


def _worker_row(site, worker_id, headers=None):
    # Lấy headers của phiên đang dùng: đăng nhập lại trên cùng TestClient sẽ thay cookie phiên,
    # khiến CSRF của phiên cũ không còn khớp (PATCH sau đó sẽ 403) — nên chỉ đăng nhập khi chưa có.
    if headers is None:
        headers = signed_in(site)
    rows = site["client"].get("/api/workers", headers=headers).json()["workers"]
    return next(r for r in rows if r["id"] == worker_id)


def test_daily_monthly_caps_saved_shown_and_applied(site):
    headers = signed_in(site)
    _add_relay_worker(site, headers)
    assert _relay_caps(site) == {"daily_usd": 5.0, "monthly_usd": 50.0}
    row = _worker_row(site, "openrouter", headers)
    assert row["api"]["caps"] == {"daily_usd": 5.0, "monthly_usd": 50.0}
    edited = site["client"].patch("/api/workers/openrouter", headers=headers, json={"daily_cap": 7})
    assert edited.status_code == 200
    assert _relay_caps(site) == {"daily_usd": 7.0, "monthly_usd": 50.0}
    assert _worker_row(site, "openrouter", headers)["api"]["caps"]["daily_usd"] == 7.0
    removed = site["client"].patch("/api/workers/openrouter", headers=headers, json={"daily_cap": None})
    assert removed.status_code == 200
    assert _relay_caps(site) == {"monthly_usd": 50.0}                 # None gỡ trần ngày


def test_negative_cap_is_rejected(site):
    headers = signed_in(site)
    bad_add = site["client"].post("/api/workers", headers=headers, json={
        "type": "openai", "id": "bad-cap", "models": ["gpt"], "api_key": "sk-x", "daily_cap": -1})
    assert bad_add.status_code == 400
    _add_relay_worker(site, headers)
    bad_patch = site["client"].patch("/api/workers/openrouter", headers=headers,
                                    json={"monthly_cap": -5})
    assert bad_patch.status_code == 400
    assert _relay_caps(site) == {"daily_usd": 5.0, "monthly_usd": 50.0}   # trần cũ còn nguyên


def test_caps_do_not_apply_to_pull_worker(site):
    headers = signed_in(site)
    response = site["client"].patch("/api/workers/kaggle-han", headers=headers,
                                   json={"daily_cap": 5})
    assert response.status_code == 400                                   # worker pull không có relay.caps


def test_quota_values_are_validated_and_kept(site):
    raw = raw_config(site["path"], launch={"kernel": "hanle/kite-worker"})
    assert validate_config(raw).providers[0].quota_gpu_seconds == 108000
    assert validate_config(raw).providers[0].concurrency == 1
    for bad_quota in ({"gpu_seconds": -1, "concurrency": 1}, {"gpu_seconds": 10, "concurrency": 0},
                      {"gpu_seconds": 1.5, "concurrency": 1}):
        broken = json.loads(json.dumps(raw))
        broken["providers"][0]["quota"] = bad_quota
        with pytest.raises(ConfigError):
            validate_config(broken)
    row = _worker_row(site, "kaggle-han")
    assert row["concurrency"] == 1


# ------------------------------------------------------------------ sao lưu config + redact secret
def test_config_backup_keeps_secrets_out(site):
    headers = signed_in(site)
    before = set(site["path"].glob("config.json.bak-*"))
    _add_relay_worker(site, headers)
    edited = site["client"].patch("/api/workers/openrouter", headers=headers, json={"daily_cap": 7})
    assert edited.status_code == 200
    backups = sorted(set(site["path"].glob("config.json.bak-*")) - before,
                     key=lambda p: p.stat().st_mtime)
    assert len(backups) >= 1
    # Bản sao lưu mới nhất là trạng thái trước lần sửa cuối (trần 5, chưa có 7): hai lần lưu
    # trong cùng một giây dùng chung tên file nên chỉ đếm >= 1, nhưng nội dung vẫn là bản cũ.
    # (POST ghi trần dạng int 5, PATCH ghi float 7.0 — so chuỗi theo hai dạng đó.)
    backup_text = backups[-1].read_text()
    assert '"daily_usd": 5' in backup_text and '"daily_usd": 7' not in backup_text
    for secret in ("sk-very-secret", WORKER_TOKEN, KAGGLE_TOKEN, NTFY_TOPIC_URL):
        assert secret not in backup_text                       # bản sao lưu chỉ giữ file: refs, không giữ key
    assert "file:" in backup_text and "api_key_openrouter" in backup_text
    everything = (site["client"].get("/api/workers", headers=headers).text
                  + json.dumps(site["store"].audit_rows()) + json.dumps(edited.json()))
    for secret in ("sk-very-secret", WORKER_TOKEN, KAGGLE_TOKEN, NTFY_TOPIC_URL):
        assert secret not in everything


def test_secret_files_are_0600_and_sealed_at_rest(site):
    headers = signed_in(site)
    _add_relay_worker(site, headers)
    key = site["path"] / "secrets" / "api_key_openrouter"
    assert key.stat().st_mode & 0o777 == 0o600
    assert "sk-very-secret" not in key.read_text()            # niêm phong, không plaintext


# ------------------------------------------------------------------ e2e tối thiểu (TestClient, luôn chạy)
def test_e2e_settings_spa_serves_and_api_answers(site):
    """Trang Cài đặt qua HTTP thật của app: SPA phục vụ /settings, API trả đúng dữ liệu máy."""
    dist = ROOT / "web" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("web/dist chưa build: cd web && npm run build")
    ctx = WebContext(site["config"], site["store"], site["ctx"].sealer,
                     ops_factory=lambda _config: site["ops"], gateway=site["gateway"],
                     clock=lambda: site["clock"]["now"], secure_cookies=False, dist=dist)
    client = TestClient(create_app(ctx), base_url="http://testserver")
    page = client.get("/settings")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert "Kite" in page.text or "root" in page.text
    assert client.get("/api/settings").status_code == 401
    login_response = client.post("/api/auth/login", json={
        "username": "han", "password": PASSWORD,
        "code": sec.totp_code(SECRET, int(site["clock"]["now"] // 30))})
    assert login_response.status_code == 200, login_response.text
    settings = client.get("/api/settings", headers={"X-CSRF-Token": login_response.json()["csrf"]})
    assert settings.status_code == 200 and settings.json()["ntfy"] is True


def test_e2e_built_bundle_contains_four_settings_sections():
    """Bundle đã build phải chứa đủ các mục của trang Cài đặt (nhãn tiếng Việt)."""
    dist = ROOT / "web" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("web/dist chưa build: cd web && npm run build")
    bundle = "".join(p.read_text(errors="ignore") for p in (dist / "assets").glob("*.js"))
    for section in BUNDLE_SECTIONS:
        assert section in bundle, f"thiếu mục {section!r} trong bundle đã build"


# ------------------------------------------------------------------ e2e trình duyệt (cần Playwright + web/dist)
@pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                    reason="KITE_WEB_PAGES=1 chạy trang trong trình duyệt (như test_web_pages.py)")
def test_e2e_settings_page_shows_four_sections_in_browser(tmp_path):
    """Mở trang Cài đặt trong Chromium thật: đăng nhập, thấy đủ các mục, mở mục Tài khoản."""
    import uvicorn

    dist = ROOT / "web" / "dist"
    assert (dist / "index.html").is_file(), "build the page first: cd web && npm ci && npm run build"
    from tests.poc.kaggle_worker.test_web_pages import SETTLE_SCRIPT

    site = make_site(tmp_path, restart=FakeRestart())
    ctx = WebContext(site["config"], site["store"], site["ctx"].sealer,
                     ops_factory=lambda _config: site["ops"], gateway=site["gateway"],
                     clock=lambda: site["clock"]["now"], events_every=0.05, secure_cookies=False,
                     dist=dist)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), "the web did not start"
        time.sleep(0.05)
    try:
        from playwright.sync_api import sync_playwright

        errors: list[str] = []
        url = f"http://localhost:{port}"
        with sync_playwright() as playwright:
            own = os.environ.get("KITE_PAGES_BROWSER")
            browser = playwright.chromium.launch(
                **({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
            try:
                page = browser.new_page()
                page.add_init_script(SETTLE_SCRIPT)
                page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
                page.on("console", lambda message: message.type == "error"
                        and not message.text.startswith("Failed to load resource")
                        and errors.append(f"{page.url}: console: {message.text}"))
                page.goto(url + "/")
                page.locator('input[autocomplete="username"]').fill("han")
                page.locator('input[autocomplete="current-password"]').fill(PASSWORD)
                page.locator('input[inputmode="numeric"]').first.click()
                page.keyboard.type(sec.totp_code(SECRET, int(NOW // 30)))
                page.keyboard.press("Enter")
                page.get_by_role("navigation").wait_for()
                # Đi thẳng bằng goto (quyết định 3b, 30/11): bấm nav từ Tổng quan
                # kẹt ở scroll-into-view vì vòng lặp 3D chiếm main thread.
                page.goto(url + "/settings")
                page.wait_for_url(f"{url}/settings")
                page.evaluate("window.__kiteQuietFrames = 0")
                page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)
                # Khung xương tải trang (Điểm 6, 03/12/2026) chạy bằng CSS thuần nên
                # không sinh đột biến DOM: "settled" có thể đạt trong lúc chunk Cài đặt
                # còn tải. Chờ skeleton biến mất và nội dung thật hiện rồi mới khẳng định.
                page.wait_for_function(
                    "() => !document.querySelector('.kite-skel')"
                    " && (document.querySelector('main')?.innerText ?? '').includes('Tài khoản')",
                    timeout=15_000)
                main = page.locator("main").inner_text(timeout=5_000)
                for section in SETTINGS_SECTIONS:
                    assert section in main, f"thiếu mục {section!r} trên trang Cài đặt"
                # Mục con 2FA nằm trong mục Tài khoản (nút mở vòng xoay app xác thực).
                assert "Đổi app xác thực" in main
                # Mở mục Tài khoản: form đổi mật khẩu hiện đủ 4 ô (mật khẩu hiện tại/mới/nhập lại/mã 2FA).
                # exact=True: "Mật khẩu mới" là chuỗi con của "Nhập lại mật khẩu mới", "Mã 2FA" là
                # chuỗi con của "Mã 2FA hiện tại" ở mục 2FA — không exact sẽ dính 2 ô.
                # Nhãn có hậu tố " *" vì 4 ô này là required (Ua4, Settings.tsx): Mantine render
                # dấu * bắt buộc vào trong <label> nên accessible name là "Mật khẩu hiện tại *".
                assert page.get_by_label("Mật khẩu hiện tại *", exact=True).is_visible()
                assert page.get_by_label("Mật khẩu mới *", exact=True).is_visible()
                assert page.get_by_label("Nhập lại mật khẩu mới *", exact=True).is_visible()
                assert page.get_by_label("Mã 2FA *", exact=True).is_visible()
                assert page.get_by_role("button", name="Đổi mật khẩu", exact=True).is_disabled()
            finally:
                browser.close()
        assert not errors, "\n".join(errors)
    finally:
        web.should_exit = True
        thread.join(10)
