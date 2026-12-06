"""Unit U10 (vòng 3, pha 4) — đòn tấn công vào logic Cài đặt + thông báo + thư ký.

Mỗi test ở đây là một đòn tấn công có chủ đích vào một biên/lỗi cụ thể:
mật khẩu biên 12/6, mã khôi phục dùng lại, TOTP rotation bằng mã sai khóa,
near_cap_pct = 0/100/101/âm/NaN/Infinity, URL ntfy lạ, trần âm/vô cực,
thư ký với 0 task/0 chi và hàng chi NaN, sao lưu JSON quét secret thô,
gateway chết → payload giám sát vẫn đứng. Lỗi thật phải đỏ trước, sửa tối
thiểu, xanh sau (xem pha4/unit-u10.md).
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import notify as ntfy_mod  # noqa: E402
from poc.kaggle_worker import secretary  # noqa: E402
from poc.kaggle_worker.config import ConfigError, redact_config, validate_config  # noqa: E402
from poc.kaggle_worker.needs_decision import scan_needs_decision  # noqa: E402
from poc.kaggle_worker.web import monitor as monitor_mod  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web import settings_store as ss  # noqa: E402
from poc.kaggle_worker.web.app import WebContext  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from poc.kaggle_worker.web.settings_api import create_router  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"  # test-only TOTP secret
PASSWORD = "mat-khau-dung-123"
NOW = 1_795_400_000.0
NTFY_URL = "https://ntfy.sh/kite-test-topic-12345"
API_KEY_VALUE = "sk-test-SECRET-api-key-value-999"
WORKER_TOKEN_VALUE = "worker-token-SECRET-value-888"


@pytest.fixture
def site(tmp_path):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    secrets = tmp_path / "secrets"
    (secrets / "worker_token_kaggle-han").write_text(WORKER_TOKEN_VALUE + "\n")
    (secrets / "api_key_deepseek").write_text(API_KEY_VALUE + "\n")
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
        return SimpleNamespace(user=user, ip="127.0.0.1", sid="sess-u10")

    app = FastAPI()
    app.include_router(create_router(ctx, auth, audit))
    client = TestClient(app)
    return {"client": client, "ctx": ctx, "store": store, "user": user, "clock": clock,
            "path": tmp_path, "config": config_path, "audit": audit_log, "sealer": sealer}


def headers() -> dict[str, str]:
    return {"x-test-auth": "yes"}


def totp_now(site, secret=SECRET, offset=0) -> str:
    return sec.totp_code(secret, int(site["clock"]["now"] // 30) + offset)


# ==================================================================== mật khẩu
def test_u10_password_problem_length_boundary_gives_length_reason():
    """11 ký tự (dù đủ phân biệt) → từ chối vì ĐỘ DÀI, đúng lý do độ dài."""
    problem = sec.password_problem("abcdefghijk")  # 11 ký tự, 11 phân biệt
    assert problem is not None and "12" in problem, problem
    assert sec.password_problem("") is not None
    assert "12" in sec.password_problem("a" * 11)


def test_u10_password_problem_simplicity_boundary_gives_simplicity_reason():
    """12 ký tự nhưng chỉ 5 phân biệt → từ chối vì ĐƠN GIẢN, không phải độ dài."""
    problem = sec.password_problem("abcdeabcdeab")  # 12 ký tự, 5 phân biệt
    assert problem == "mật khẩu quá đơn giản", problem
    assert sec.password_problem("aaaaaaaaaaaa") == "mật khẩu quá đơn giản"
    assert sec.password_problem("abababababab") == "mật khẩu quá đơn giản"


def test_u10_password_problem_exactly_12_chars_6_distinct_passes():
    """Đúng biên 12 ký tự / 6 ký tự phân biệt → đạt (không từ chối oan)."""
    assert sec.password_problem("abcdefabcdef") is None  # 12 ký tự, 6 phân biệt
    assert sec.password_problem("mat-khau-dung-123") is None
    assert sec.password_problem("🔑🔑🔑🔑🔑🔑abcdef") is None  # unicode: 12 code point, 7 phân biệt


def test_u10_password_problem_length_reason_wins_over_simplicity():
    """Vừa ngắn vừa đơn giản → lý do độ dài được nêu trước (thứ tự kiểm tra)."""
    problem = sec.password_problem("aaaaa")
    assert problem is not None and "12" in problem, problem


def test_u10_set_password_store_rejects_with_same_reasons(site):
    store, user = site["store"], site["user"]
    before = store.user(user.id).password_hash
    with pytest.raises(ss.SettingsError, match="12"):
        ss.set_password(store, user.id, "abcdefghijk")
    with pytest.raises(ss.SettingsError, match="đơn giản"):
        ss.set_password(store, user.id, "abcdeabcdeab")
    assert store.user(user.id).password_hash == before  # từ chối → hash không đổi


# ==================================================================== mã khôi phục
def test_u10_recovery_code_reuse_is_refused_even_typed_sloppily(site):
    """Mã khôi phục dùng 1 lần: lần 2 từ chối, kể cả gõ thường/không gạch."""
    store, user = site["store"], site["user"]
    codes = ss.regenerate_recovery_codes(store, user.id)
    assert len(codes) == 10 and len(set(codes)) == 10
    code = codes[0]
    assert store.use_recovery_code(user.id, sec.recovery_digest(code)) is True
    assert store.use_recovery_code(user.id, sec.recovery_digest(code)) is False
    sloppy = code.lower().replace("-", "")
    assert store.use_recovery_code(user.id, sec.recovery_digest(sloppy)) is False
    assert store.recovery_codes_left(user.id) == 9


def test_u10_recovery_wrong_code_does_not_burn_a_real_one(site):
    store, user = site["store"], site["user"]
    codes = ss.regenerate_recovery_codes(store, user.id)
    assert store.use_recovery_code(user.id, sec.recovery_digest("ZZZZ-ZZZZ-ZZZZ")) is False
    assert store.recovery_codes_left(user.id) == 10
    # Bộ mới thay bộ cũ toàn bộ: mã cũ chết ngay khi sinh lại.
    fresh = ss.regenerate_recovery_codes(store, user.id)
    assert store.use_recovery_code(user.id, sec.recovery_digest(codes[1])) is False
    assert store.use_recovery_code(user.id, sec.recovery_digest(fresh[1])) is True


# ==================================================================== TOTP đăng ký lại
def test_u10_totp_rotation_refuses_old_key_code(site):
    """Confirm rotation bằng mã của khóa CŨ → từ chối; khóa cũ vẫn sống, pending giữ nguyên."""
    store, user, sealer = site["store"], site["user"], site["sealer"]
    pending_secret, _uri = ss.begin_totp_rotation(store, user.id, sealer, "han")
    assert ss.confirm_totp_rotation(store, user.id, sealer, totp_now(site, SECRET),
                                    now=site["clock"]["now"]) is None
    after = store.user(user.id)
    assert after.totp_pending  # rotation vẫn đang chờ
    assert sealer.unseal(after.totp_secret) == SECRET  # khóa cũ chưa bị thay
    codes = ss.confirm_totp_rotation(store, user.id, sealer, totp_now(site, pending_secret),
                                     now=site["clock"]["now"])
    assert codes is not None and len(codes) == 10
    assert sealer.unseal(store.user(user.id).totp_secret) == pending_secret


def test_u10_totp_rotation_second_begin_kills_first_pending(site):
    """Begin lần 2 → mã của pending lần 1 chết; confirm 2 lần → lần 2 từ chối."""
    store, user, sealer = site["store"], site["user"], site["sealer"]
    first_secret, _ = ss.begin_totp_rotation(store, user.id, sealer, "han")
    second_secret, _ = ss.begin_totp_rotation(store, user.id, sealer, "han")
    assert first_secret != second_secret
    assert ss.confirm_totp_rotation(store, user.id, sealer, totp_now(site, first_secret),
                                    now=site["clock"]["now"]) is None
    codes = ss.confirm_totp_rotation(store, user.id, sealer, totp_now(site, second_secret),
                                     now=site["clock"]["now"])
    assert codes is not None and len(codes) == 10
    assert ss.confirm_totp_rotation(store, user.id, sealer, totp_now(site, second_secret),
                                    now=site["clock"]["now"]) is None  # pending đã xóa
    assert ss.confirm_totp_rotation(store, user.id, sealer, "123456",
                                    now=site["clock"]["now"]) is None  # không có rotation chờ


# ==================================================================== near_cap_pct
def test_u10_near_cap_pct_zero_is_valid_end_to_end(site):
    """near_cap_pct=0 HỢP LỆ (cảnh báo ngay khi có chi): PUT 200, lưu được, đọc lại 0.

    Đây là tồn dư e2e trả 400: router+store cho 0 nhưng config validator loại 0.
    """
    client = site["client"]
    response = client.put("/api/settings/notifications", headers=headers(),
                          json={"enabled": True, "url": NTFY_URL, "near_cap_pct": 0})
    assert response.status_code == 200, response.text
    assert response.json()["near_cap_pct"] == 0
    status = client.get("/api/settings/notifications", headers=headers())
    assert status.json() == {"enabled": True, "near_cap_pct": 0}
    assert site["ctx"].config().notify.near_cap_pct == 0  # config nạp lại được


@pytest.mark.parametrize("pct", [100, 80, 0.5])
def test_u10_near_cap_pct_valid_values_save(site, pct):
    response = site["client"].put("/api/settings/notifications", headers=headers(),
                                   json={"enabled": True, "url": NTFY_URL, "near_cap_pct": pct})
    assert response.status_code == 200, response.text
    assert response.json()["near_cap_pct"] == pct


@pytest.mark.parametrize("pct", [101, 100.0001, -1, -0.1, "80", True, None])
def test_u10_near_cap_pct_bad_values_are_400_not_500(site, pct):
    response = site["client"].put("/api/settings/notifications", headers=headers(),
                                   json={"enabled": True, "url": NTFY_URL, "near_cap_pct": pct})
    assert response.status_code == 400, (pct, response.text)


@pytest.mark.parametrize("raw", [b'{"enabled": true, "url": "' + NTFY_URL.encode() + b'", "near_cap_pct": NaN}',
                                 b'{"enabled": true, "url": "' + NTFY_URL.encode() + b'", "near_cap_pct": Infinity}'])
def test_u10_near_cap_pct_nan_infinity_json_is_400(site, raw):
    response = site["client"].put("/api/settings/notifications",
                                   headers={**headers(), "content-type": "application/json"},
                                   content=raw)
    assert response.status_code == 400, response.text


def test_u10_config_notify_validator_boundaries(site):
    raw = json.loads(site["config"].read_text())
    for good in (0, 0.0, 80, 100):
        raw["notify"] = {"ntfy": "file:/tmp/ntfy_url", "near_cap_pct": good}
        assert validate_config(raw).notify.near_cap_pct == float(good)
    for bad in (100.0001, -0.1, float("nan"), float("inf"), True, "80"):
        raw["notify"] = {"ntfy": "file:/tmp/ntfy_url", "near_cap_pct": bad}
        with pytest.raises(ConfigError):
            validate_config(raw)


class _FakeJournal:
    def __init__(self, records=None):
        self._records = records or {}

    def read(self, name, since=None):
        return list(self._records.get(name, []))


class _FakeStore:
    def list_tasks(self):
        return []


class _FakeLedger:
    def __init__(self, spent_map):
        self._map = spent_map

    def spent(self, worker_id, now=None):
        return self._map.get(worker_id, (0.0, 0.0))


def test_u10_scan_near_cap_zero_warns_only_when_spend_happens(tmp_path):
    """Ngưỡng 0: chưa chi → im lặng; chi 1 xu → cảnh báo quota_near. Không raise."""
    caps = {"deepseek": {"daily_usd": 100.0, "monthly_usd": 100.0}}
    quiet = scan_needs_decision(_FakeStore(), _FakeJournal(), tmp_path,
                                _FakeLedger({"deepseek": (0.0, 0.0)}),
                                near_cap_pct=0, caps=caps, clock=lambda: NOW)
    assert [i for i in quiet if i["kind"] == "quota_near"] == []
    spent = scan_needs_decision(_FakeStore(), _FakeJournal(), tmp_path,
                                _FakeLedger({"deepseek": (0.01, 0.0)}),
                                near_cap_pct=0, caps=caps, clock=lambda: NOW)
    fired = [i for i in spent if i["kind"] == "quota_near"]
    assert len(fired) == 1 and fired[0]["key"] == "quota:deepseek:daily", fired


@pytest.mark.parametrize("bad", [101, -1, True, float("nan"), float("inf"), "80"])
def test_u10_scan_near_cap_bad_threshold_raises_clearly(tmp_path, bad):
    with pytest.raises(ValueError, match="near_cap_pct"):
        scan_needs_decision(_FakeStore(), _FakeJournal(), tmp_path, None,
                            near_cap_pct=bad, caps=None, clock=lambda: NOW)


# ==================================================================== ntfy URL
@pytest.mark.parametrize("url", [
    "", "   ", "ntfy.sh/topic", "ftp://ntfy.sh/topic", "https://ntfy.sh/",
    "https://ntfy.sh/a/b", "https:///topic", "javascript://x/y",
    "https://ntfy.sh/to pic", "https://ntfy.sh/topic!", "https://ntfy.sh/topic.name",
    "https://ntfy.sh/" + "a" * 65, "https://ntfy.sh/töpic",
])
def test_u10_ntfy_split_url_rejects_strange_urls(url):
    with pytest.raises(ValueError, match="ntfy URL"):
        ntfy_mod.split_url(url)


@pytest.mark.parametrize("url,expected", [
    ("https://ntfy.sh/kite-abc_123", ("https://ntfy.sh", "kite-abc_123")),
    ("https://ntfy.sh/kite-abc/", ("https://ntfy.sh", "kite-abc")),
    ("http://localhost:8080/my-topic", ("http://localhost:8080", "my-topic")),
    ("https://ntfy.example.com:8443/" + "a" * 64, ("https://ntfy.example.com:8443", "a" * 64)),
])
def test_u10_ntfy_split_url_accepts_valid_topics(url, expected):
    assert ntfy_mod.split_url(url) == expected


def test_u10_ntfy_send_bad_url_never_reaches_network():
    calls = []

    def opener(request, timeout=None):
        calls.append(request)
        raise AssertionError("opener must not be called for a bad URL")

    with pytest.raises(ValueError, match="ntfy URL"):
        ntfy_mod.send("https://ntfy.sh/to pic", "t", "m", opener=opener)
    assert calls == []


def test_u10_ntfy_put_bad_url_is_400_and_config_untouched(site):
    client = site["client"]
    ok = client.put("/api/settings/notifications", headers=headers(),
                    json={"enabled": True, "url": NTFY_URL, "near_cap_pct": 70})
    assert ok.status_code == 200, ok.text
    bad = client.put("/api/settings/notifications", headers=headers(),
                     json={"enabled": True, "url": "https://ntfy.sh/to pic", "near_cap_pct": 10})
    assert bad.status_code == 400, bad.text
    assert "ntfy" in bad.json()["detail"]
    status = client.get("/api/settings/notifications", headers=headers()).json()
    assert status == {"enabled": True, "near_cap_pct": 70}  # lần lưu hỏng không đổi gì


def test_u10_ntfy_url_non_string_is_clear_400(site):
    response = site["client"].put("/api/settings/notifications", headers=headers(),
                                   json={"enabled": True, "url": 12345})
    assert response.status_code == 400, response.text


# ==================================================================== giới hạn & chi phí
@pytest.mark.parametrize("patch", [
    {"daily_usd": -1}, {"monthly_usd": -0.01}, {"kaggle_quota_hours": 0},
    {"kaggle_quota_hours": 168.5}, {"kaggle_quota_hours": -3},
    {"warn_pct": 101}, {"warn_pct": -1}, {"warn_pct": "80"},
])
def test_u10_system_limits_bad_values_400_and_nothing_written(site, patch):
    response = site["client"].put("/api/settings/limits", headers=headers(),
                                   json={"system": patch})
    assert response.status_code == 400, (patch, response.text)
    assert not (site["path"] / "settings-limits.json").exists()


@pytest.mark.parametrize("raw", [b'{"system": {"daily_usd": Infinity}}',
                                 b'{"system": {"monthly_usd": NaN}}',
                                 b'{"system": {"warn_pct": -Infinity}}',
                                 b'{"providers": [{"id": "deepseek", "daily_usd": Infinity}]}'])
def test_u10_limits_non_finite_json_is_400_not_500(site, raw):
    response = site["client"].put("/api/settings/limits",
                                   headers={**headers(), "content-type": "application/json"},
                                   content=raw)
    assert response.status_code == 400, response.text


def test_u10_system_limits_zero_cap_and_warn_boundaries(site):
    client = site["client"]
    response = client.put("/api/settings/limits", headers=headers(),
                          json={"system": {"daily_usd": 0, "monthly_usd": 0, "warn_pct": 0}})
    assert response.status_code == 200, response.text
    system = response.json()["system"]
    assert system["daily_usd"] == 0 and system["warn_pct"] == 0
    response = client.put("/api/settings/limits", headers=headers(),
                          json={"system": {"warn_pct": 100, "kaggle_quota_hours": 168}})
    assert response.status_code == 200, response.text
    assert response.json()["system"]["kaggle_quota_hours"] == 168


def test_u10_per_worker_negative_cap_and_quota_boundaries(site):
    client = site["client"]
    for entry in ({"id": "deepseek", "daily_usd": -5},
                  {"id": "deepseek", "monthly_usd": -1},
                  {"id": "kaggle-han", "kaggle_quota_hours": 0},
                  {"id": "kaggle-han", "kaggle_quota_hours": 169}):
        response = client.put("/api/settings/limits", headers=headers(),
                              json={"providers": [entry]})
        assert response.status_code == 400, (entry, response.text)
    ok = client.put("/api/settings/limits", headers=headers(),
                    json={"providers": [{"id": "kaggle-han", "kaggle_quota_hours": 168}]})
    assert ok.status_code == 200, ok.text


def test_u10_system_limits_corrupt_file_reads_defaults_and_save_repairs(site):
    path = site["path"] / "settings-limits.json"
    path.write_text('{"daily_usd": -5, "warn_pct": 80}')
    view = site["client"].get("/api/settings/limits", headers=headers()).json()
    assert view["system"]["corrupt"] is True
    assert view["system"]["daily_usd"] is None and view["system"]["warn_pct"] == 80
    saved = site["client"].put("/api/settings/limits", headers=headers(),
                                json={"system": {"daily_usd": 25}})
    assert saved.status_code == 200, saved.text
    assert saved.json()["system"]["corrupt"] is False
    assert json.loads(path.read_text())["daily_usd"] == 25


def test_u10_system_progress_zero_cap_warns_only_with_spend(site):
    """Trần tháng 0 = dừng cứng: có chi → at_warn; chưa chi → không cảnh báo giả."""
    from poc.kaggle_worker.web.settings_api import _system_progress

    config = site["ctx"].config()

    def ctx_with(spend_month, kaggle_records=()):
        return SimpleNamespace(
            clock=lambda: NOW,
            ledger=lambda: _FakeLedger({"deepseek": (0.0, spend_month)}),
            journal=lambda: _FakeJournal({"gateway": list(kaggle_records)}))

    system = {"daily_usd": None, "monthly_usd": 0, "kaggle_quota_hours": None, "warn_pct": 80.0}
    assert _system_progress(ctx_with(0.0), config, system)["at_warn"] is False
    progress = _system_progress(ctx_with(0.5), config, system)
    assert progress["at_warn"] is True and progress["spend_month_pct"] is None

    system = {"daily_usd": None, "monthly_usd": 100.0, "kaggle_quota_hours": 10.0, "warn_pct": 80.0}
    progress = _system_progress(
        ctx_with(85.0, [{"worker": "kaggle-han", "ts": NOW - 60, "run_s": 3600}]),
        config, system)
    assert progress["spend_month_pct"] == 85.0 and progress["at_warn"] is True
    assert progress["kaggle_used_hours"] == 1.0 and progress["kaggle_pct_used"] == 10.0


def test_u10_system_progress_nan_journal_rows_do_not_poison(site):
    """Hàng journal run_s=NaN/Infinity (dòng hỏng) không được làm số giờ thành NaN."""
    from poc.kaggle_worker.web.settings_api import _system_progress

    config = site["ctx"].config()
    records = [{"worker": "kaggle-han", "ts": NOW - 60, "run_s": float("nan")},
               {"worker": "kaggle-han", "ts": NOW - 60, "run_s": float("inf")},
               {"worker": "kaggle-han", "ts": NOW - 60, "run_s": 1800}]
    ctx = SimpleNamespace(clock=lambda: NOW, ledger=lambda: None,
                          journal=lambda: _FakeJournal({"gateway": records}))
    system = {"daily_usd": None, "monthly_usd": None, "kaggle_quota_hours": 30.0, "warn_pct": 80.0}
    progress = _system_progress(ctx, config, system)
    assert progress["kaggle_used_hours"] == 0.5, progress
    assert progress["kaggle_pct_used"] == pytest.approx(1.7, abs=0.05)
    assert "nan" not in json.dumps(progress).lower()


# ==================================================================== thư ký
DAY = date(2026, 12, 3)


def _bangkok_ts(day: date, hour=12, minute=0, second=0.0) -> float:
    start, _end = secretary.bangkok_day_bounds(day)
    return start + hour * 3600 + minute * 60 + second


def test_u10_secretary_zero_tasks_zero_spend_reports_zeros_not_nan():
    data = secretary.collect_daily_data(day=DAY, runs=[], spend_records=[],
                                        needs_decision_items=[])
    assert data["done"] == [] and data["failed"] == []
    assert data["spend_total_usd"] == 0.0 and data["spend_by_worker"] == {}
    report = secretary.build_daily_report(data, day=DAY)
    assert "- Xong: 0" in report and "- Hỏng: 0" in report
    assert "$0.0000" in report
    assert "nan" not in report.lower() and "inf" not in report.lower()
    _title, body, _tags, _prio = secretary.daily_report_message(DAY, data)
    assert "Task xong: 0, hỏng: 0" in body and "$0.00" in body
    assert "nan" not in body.lower()


def test_u10_secretary_counts_tasks_and_spend_exactly():
    runs = [
        {"task_id": "t1", "status": "done", "ts": _bangkok_ts(DAY, 9)},
        {"task_id": "t2", "status": "error", "reason": "test đỏ", "ts": _bangkok_ts(DAY, 10)},
        {"task_id": "t3", "status": "done", "ts": _bangkok_ts(DAY, 11)},
        {"task_id": "t3", "status": "error", "reason": "chạy lại hỏng", "ts": _bangkok_ts(DAY, 12)},
        {"task_id": "t4", "status": "done", "ts": _bangkok_ts(date(2026, 12, 4), 0, 0, 0.0)},  # ngày sau
    ]
    spend = [
        {"worker": "deepseek", "usd": 1.25, "ts": _bangkok_ts(DAY, 9)},
        {"worker": "deepseek", "usd": 0.75, "ts": _bangkok_ts(DAY, 23, 59, 59.0)},
        {"worker": "openai", "usd": 2.5, "ts": _bangkok_ts(DAY, 0, 0, 0.0)},
        {"worker": "openai", "usd": 9.99, "ts": _bangkok_ts(date(2026, 12, 4), 0, 0, 0.0)},
    ]
    data = secretary.collect_daily_data(day=DAY, runs=runs, spend_records=spend)
    assert [r["task_id"] for r in data["done"]] == ["t1"]
    assert [r["task_id"] for r in data["failed"]] == ["t2", "t3"]  # t3 tính theo lần chạy cuối
    assert data["spend_total_usd"] == 4.5
    assert data["spend_by_worker"] == {"deepseek": 2.0, "openai": 2.5}
    report = secretary.build_daily_report(data, day=DAY)
    assert "- Xong: 1" in report and "- Hỏng: 2" in report and "$4.5000" in report


def test_u10_secretary_nan_and_infinite_spend_rows_are_skipped():
    """Hàng chi NaN/Infinity là hàng hỏng: bỏ qua, tổng không thành NaN."""
    spend = [
        {"worker": "deepseek", "usd": float("nan"), "ts": _bangkok_ts(DAY, 9)},
        {"worker": "deepseek", "usd": float("inf"), "ts": _bangkok_ts(DAY, 9)},
        {"worker": "deepseek", "usd": float("-inf"), "ts": _bangkok_ts(DAY, 9)},
        {"worker": "deepseek", "usd": True, "ts": _bangkok_ts(DAY, 9)},
        {"worker": "deepseek", "usd": 1.5, "ts": float("nan")},
        {"worker": "deepseek", "usd": 1.5, "ts": _bangkok_ts(DAY, 9)},
    ]
    total, by_worker = secretary.spend_for_bangkok_day(spend, DAY)
    assert total == 1.5 and by_worker == {"deepseek": 1.5}
    assert math.isfinite(total)


def test_u10_secretary_bangkok_day_boundaries():
    start, end = secretary.bangkok_day_bounds(DAY)
    assert end - start == 86400.0
    assert secretary.bangkok_date_of(start) == DAY
    assert secretary.bangkok_date_of(end - 0.001) == DAY
    assert secretary.bangkok_date_of(end) == date(2026, 12, 4)
    # 00:00 Bangkok = 17:00 UTC hôm trước (UTC+7, không DST).
    assert datetime.fromtimestamp(start, tz=timezone.utc).hour == 17
    assert secretary.default_report_date(
        datetime(2026, 12, 4, 0, 0, tzinfo=secretary.BANGKOK)) == DAY
    assert secretary.parse_report_date("2026-02-30") is None
    assert secretary.parse_report_date("2026-2-3") is None
    assert secretary.parse_report_date("2026-12-03") == DAY


def test_u10_secretary_run_daily_report_empty_day_saves_and_notifies(tmp_path):
    sent = []

    class Notifier:
        def __bool__(self):
            return True

        def __call__(self, title, message, *, tags=(), priority=3):
            sent.append((title, message))

    result = secretary.run_daily_report(tmp_path, day="2026-12-03", runs=[],
                                        spend_records=[], notifier=Notifier())
    assert result["notified"] is True and result["needs_decision_available"] is False
    text = (tmp_path / "secretary" / "reports" / "2026-12-03.md").read_text(encoding="utf-8")
    assert "- Xong: 0" in text and "$0.0000" in text
    assert len(sent) == 1 and "Task xong: 0, hỏng: 0" in sent[0][1]
    assert secretary.list_reports(tmp_path)[0]["date"] == "2026-12-03"
    assert secretary.load_report(tmp_path, "2026-12-03") == text


# ==================================================================== sao lưu cấu hình
def test_u10_backup_json_contains_no_raw_secrets(site):
    response = site["client"].get("/api/settings/backup", headers=headers())
    assert response.status_code == 200, response.text
    payload = response.json()
    text = response.text
    for secret_value in (API_KEY_VALUE, WORKER_TOKEN_VALUE, SECRET, PASSWORD):
        assert secret_value not in text
    assert "file:" not in text and "env:" not in text  # tham chiếu secret cũng không lộ
    providers = {p["id"]: p for p in payload["providers"]}
    assert providers["deepseek"]["secrets"] == {"api_key": "<reference-redacted>"}
    assert providers["deepseek"]["model"] == "deepseek-chat"  # trường thường vẫn đủ
    assert payload["notify"] == {"configured": False, "near_cap_pct": 80}
    assert "attachment" in response.headers["content-disposition"]


def test_u10_redact_config_env_secret_ref_never_leaks_name_or_value(site):
    raw = json.loads(site["config"].read_text())
    raw["providers"][1]["secrets"] = {"api_key": "env:MY_PRIVATE_API_KEY"}
    redacted = redact_config(validate_config(raw))
    dumped = json.dumps(redacted)
    assert "MY_PRIVATE_API_KEY" not in dumped and "env:" not in dumped
    assert redacted["providers"][1]["secrets"] == {"api_key": "<reference-redacted>"}
    # launch.token là chế độ ("per-launch"), không phải giá trị secret — giữ nguyên là đúng.
    kaggle = next(p for p in redacted["providers"] if p["id"] == "kaggle-han")
    assert kaggle["launch"]["token"] == "per-launch"


# ==================================================================== watchdog gateway
def _monitor_ctx(site, gateway, journal_records=None):
    config = site["ctx"].config()

    async def gw(method, path, body):
        return gateway()

    return SimpleNamespace(
        config=lambda: config, clock=lambda: NOW,
        ledger=lambda: _FakeLedger({"deepseek": (1.0, 5.0)}),
        journal=lambda: _FakeJournal(journal_records or {}),
        gateway=gw, quota=None, state_dir=site["path"])


def test_u10_watchdog_gateway_dead_payload_stands_and_marks_not_alive(site):
    """Gateway chết: payload giám sát không sập, mọi worker đọc 'không sống'."""
    def dead():
        raise ConnectionError("gateway không trả lời")

    payload = asyncio.run(monitor_mod.build_monitor_payload(_monitor_ctx(site, dead)))
    assert payload["workers"], payload
    assert all(w["alive"] is False for w in payload["workers"])
    assert payload["totals"]["month_usd"] == 5.0  # số chi vẫn tính được từ sổ


def test_u10_watchdog_gateway_garbled_status_is_not_alive(site):
    payload = asyncio.run(monitor_mod.build_monitor_payload(
        _monitor_ctx(site, lambda: {"workers": "rác"})))
    assert all(w["alive"] is False for w in payload["workers"])


def test_u10_watchdog_gateway_alive_marks_worker_alive(site):
    def alive():
        return {"workers": [{"worker_id": "deepseek", "alive": True, "busy": False}]}

    payload = asyncio.run(monitor_mod.build_monitor_payload(_monitor_ctx(site, alive)))
    by_id = {w["id"]: w for w in payload["workers"]}
    assert by_id["deepseek"]["alive"] is True
    assert by_id["kaggle-han"]["alive"] is False


def test_u10_monitor_nan_journal_rows_do_not_poison_payload(site):
    """run_s=NaN / hours='rác' trong journal: payload không NaN, không 500."""
    records = {"gateway": [{"worker": "kaggle-han", "ts": NOW - 60, "run_s": float("nan")},
                           {"worker": "kaggle-han", "ts": NOW - 60, "run_s": 3600}],
               "spend": []}
    payload = asyncio.run(monitor_mod.build_monitor_payload(
        _monitor_ctx(site, lambda: {}, records)))
    kaggle = next(w for w in payload["workers"] if w["id"] == "kaggle-han")
    assert kaggle["kaggle"]["used_gpu_seconds"] == 3600.0, kaggle
    assert "nan" not in json.dumps(payload).lower()


def test_u10_kaggle_usage_stores_skip_nan_run_s():
    """Cùng lớp lỗi NaN ở monitor_store/overview_store: số quota không thành NaN."""
    from poc.kaggle_worker.web import monitor_store, overview_store

    records = [{"worker": "kaggle-han", "ts": NOW - 60, "run_s": float("nan")},
               {"worker": "kaggle-han", "ts": NOW - 60, "run_s": float("inf")},
               {"worker": "kaggle-han", "ts": float("nan"), "run_s": 9999},
               {"worker": "kaggle-han", "ts": NOW - 60, "run_s": 3600}]
    usage = monitor_store.kaggle_usage(records, "kaggle-han", 108000, NOW)
    assert usage["used_gpu_seconds"] == 3600.0, usage
    assert usage["pct_used"] == pytest.approx(3.3, abs=0.05)
    journal = _FakeJournal({"gateway": records})
    assert overview_store._kaggle_used_seconds(journal, "kaggle-han", NOW - 7 * 86400) == 3600.0


def test_u10_runpod_hours_junk_rows_are_skipped_not_raised():
    records = [{"kind": "pod", "worker": "pod-1", "hours": "rác"},
               {"kind": "pod", "worker": "pod-1", "hours": float("nan")},
               {"kind": "pod", "worker": "pod-1", "hours": 2.5},
               {"kind": "pod", "worker": "pod-1", "hours": True},
               {"kind": "other", "worker": "pod-1", "hours": 9}]
    assert monitor_mod._runpod_hours_records(records, "pod-1") == 2.5
