"""U5 (Pha 4, vòng 3) — Unit: logic Tổng quan + trạng thái Giám sát phía BE.

Tấn công vào các đường gateway trả dữ liệu dạng lạ / gateway sập-chậm:
``observe_gateway_status`` (workers không phải list), ``office_state``,
``GET /api/overview`` khi gateway trả lỗi HTTP hoặc payload không phải dict,
probe gateway của Giám sát (thử lại 1 lần, payload lạ), ``normalize_service``
với số không hữu hạn, ``_QuotaCache`` nguội và fail-fast 3s của gateway GET.
Nguyên tắc chung (mẫu U1 ``workers.worker_rows``): không có bằng chứng dùng
được thì không khẳng định — giữ trạng thái cũ / "unknown", không bao giờ 500.
"""

from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from poc.kaggle_worker.cli import _QuotaCache, _gateway_timeout_seconds
from poc.kaggle_worker.config import ProviderConfig
from poc.kaggle_worker.web import workers as wk
from poc.kaggle_worker.web.monitor_api import Probes, PgProbe, normalize_service
from poc.kaggle_worker.web.overview_store import office_state


def _provider(wid="kaggle-han", enabled=True):
    return ProviderConfig(id=wid, adapter="pull", enabled=enabled, model="m1",
                          capabilities=("coding",), quota_gpu_seconds=0, concurrency=1,
                          secrets={}, relay=None)


def _config(*providers):
    return SimpleNamespace(providers=list(providers))


def _status(*loaded):
    return {"workers": [{"worker_id": wid, "alive": True, "busy": False} for wid in loaded],
            "queued_jobs": 0, "running_jobs": 0}


# ---------------------------------------------------------------- observe_gateway_status
def test_observe_junk_workers_keep_last_loaded(tmp_path):
    """workers dạng lạ (số/chuỗi/dict/thiếu khóa) không được ghi đè last_loaded
    thành rỗng (sẽ bật pending restart sai) và không được ném lỗi."""
    cfg = _config(_provider(enabled=True))
    seen = wk.observe_gateway_status(tmp_path, cfg, _status("kaggle-han"), now=100.0)
    assert seen["last_loaded"] == ["kaggle-han"] and seen["restart_needed"] is False

    for junk in ({"workers": 42}, {"workers": "kaggle-han"},
                 {"workers": {"kaggle-han": {"alive": True}}}, {}, {"workers": None}):
        out = wk.observe_gateway_status(tmp_path, cfg, junk, now=110.0)
        assert out["last_loaded"] == ["kaggle-han"], junk
        assert out["restart_needed"] is False, junk
        state = json.loads((tmp_path / wk.RESTART_STATE_FILE).read_text(encoding="utf-8"))
        assert state["last_loaded"] == ["kaggle-han"], junk


def test_observe_non_dict_status_is_not_reachable_and_keeps_state(tmp_path):
    cfg = _config(_provider(enabled=True))
    wk.observe_gateway_status(tmp_path, cfg, _status("kaggle-han"), now=100.0)
    for junk in (["kaggle-han"], "ok", 42, True):
        out = wk.observe_gateway_status(tmp_path, cfg, junk, now=110.0)
        assert out["gateway_reachable"] is False, junk
        assert out["last_loaded"] == ["kaggle-han"], junk
        assert out["restart_needed"] is False, junk


def test_observe_skips_junk_worker_entries(tmp_path):
    cfg = _config(_provider(enabled=True))
    status = {"workers": [42, "x", None, {"nope": 1}, {"worker_id": ""},
                          {"worker_id": "kaggle-han", "alive": True}]}
    out = wk.observe_gateway_status(tmp_path, cfg, status, now=100.0)
    assert out["last_loaded"] == ["kaggle-han"]
    assert out["restart_needed"] is False and out["gateway_reachable"] is True


def test_observe_junk_status_before_any_good_read_affirms_nothing(tmp_path):
    """Chưa từng thấy gateway trả lời dùng được: status lạ không tạo last_loaded
    rỗng (rỗng = khẳng định gateway không nạp worker nào)."""
    cfg = _config(_provider(enabled=True))
    out = wk.observe_gateway_status(tmp_path, cfg, {"workers": 42}, now=100.0)
    assert out["last_loaded"] is None
    assert out["restart_needed"] is False


# ---------------------------------------------------------------- office_state
def test_office_state_junk_gateway_status_never_raises():
    for junk in (["x"], "up", 42, {"workers": 42, "queued_jobs": "abc", "running_jobs": None},
                 {"workers": "w1", "queued_jobs": [1], "running_jobs": {}}):
        out = office_state(junk)
        assert out["workers"] == [], junk
        assert out["queue"] == {"queued_jobs": 0, "running_jobs": 0}, junk
    assert office_state(["x"])["gateway_up"] is False
    assert office_state({"workers": 42})["gateway_up"] is True


def test_office_state_worker_state_matrix_and_junk_numbers():
    status = {"queued_jobs": "3", "running_jobs": 2.0, "workers": [
        42, "x", None,
        {"worker_id": "busy-w", "alive": True, "busy": True, "running": "x", "draining": False},
        {"worker_id": "idle-w", "alive": True, "busy": False, "running": 0},
        {"worker_id": "drain-w", "alive": True, "busy": False, "draining": True},
        {"worker_id": "start-w", "alive": False, "busy": False, "draining": True},
        {"worker_id": "off-w", "alive": False, "busy": True, "draining": False},
    ]}
    out = office_state(status)
    states = {w["id"]: w["state"] for w in out["workers"]}
    assert states == {"busy-w": "busy", "idle-w": "idle", "drain-w": "starting",
                      "start-w": "starting", "off-w": "off"}
    assert out["queue"] == {"queued_jobs": 3, "running_jobs": 2}
    busy = next(w for w in out["workers"] if w["id"] == "busy-w")
    assert busy["running"] == 0          # "x" không phải số chạy thật
    assert out["lead_agent"]["busy"] is True


# ---------------------------------------------------------------- /api/overview route
def _site_with_gateway(tmp_path, gateway):
    from tests.poc.kaggle_worker.test_monitor_page import _make_site, signed_in

    site = _make_site(tmp_path)
    site["ctx"].gateway = gateway
    signed_in(site)
    return site


def test_overview_gateway_http_error_is_gateway_down_not_500(tmp_path):
    """ctx.gateway ném ValueError khi gateway trả HTTP>=400 (cli.gateway):
    Tổng quan phải hiện gateway_up=false, không 500."""
    async def gateway(method, path, body):
        raise ValueError("gateway HTTP 500")

    site = _site_with_gateway(tmp_path, gateway)
    response = site["client"].get("/api/overview")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["gateway_up"] is False and body["gateway_reachable"] is False
    assert body["queued_jobs"] == 0 and body["running_jobs"] == 0
    assert all(w["gateway_state"] == "unknown" for w in body["workers"])


def test_overview_garbled_gateway_payloads_are_not_500(tmp_path):
    payloads = iter([["x"], {"workers": 42, "queued_jobs": "abc"}, {"workers": "kaggle-han"}])

    async def gateway(method, path, body):
        return next(payloads)

    site = _site_with_gateway(tmp_path, gateway)
    for _ in range(3):
        response = site["client"].get("/api/overview")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["gateway_up"] is False or body["gateway_reachable"] is True
        assert all(w["gateway_state"] == "unknown" for w in body["workers"])


def test_overview_quota_failure_is_null_not_500(tmp_path):
    site = _site_with_gateway(tmp_path, site_gateway_ok())

    async def quota():
        raise RuntimeError("kaggle cli hỏng")

    site["ctx"].quota = quota
    response = site["client"].get("/api/overview")
    assert response.status_code == 200, response.text
    assert response.json()["gpu_quota"] is None


def site_gateway_ok():
    async def gateway(method, path, body):
        return {"workers": [{"worker_id": "kaggle-han", "alive": True, "busy": False,
                             "running": 0, "slots": 2, "loaded_model": "qwen3.6",
                             "version": "abc", "switch": {"on": True, "auto": True}}],
                "queued_jobs": 1, "running_jobs": 0}

    return gateway


def test_workers_route_gateway_http_error_is_not_500(tmp_path):
    async def gateway(method, path, body):
        raise ValueError("gateway HTTP 503")

    site = _site_with_gateway(tmp_path, gateway)
    response = site["client"].get("/api/workers")
    assert response.status_code == 200, response.text
    assert response.json()["gateway_up"] is False


# ---------------------------------------------------------------- fail-fast + quota cache
def test_gateway_get_fail_fast_3s_not_30s():
    assert _gateway_timeout_seconds("GET", "/status") == 3.0
    assert _gateway_timeout_seconds("GET", "/kite/browser/status") == 3.0
    assert _gateway_timeout_seconds("POST", "/status") == 30.0
    assert _gateway_timeout_seconds("POST", "/kite/wake") == 600.0
    assert _gateway_timeout_seconds("POST", "/kite/browser/open") == 600.0


def test_quota_cache_cold_slow_read_answers_empty_within_cold_wait():
    release = threading.Event()
    calls = []

    def read():
        calls.append(1)
        release.wait(5)
        return {"kaggle-han": {"status": "ok"}}

    async def scenario():
        cache = _QuotaCache(read, cold_wait=0.05)
        start = time.perf_counter()
        assert await cache.get() == {}
        assert time.perf_counter() - start < 1.0     # không treo theo lần đọc nguội
        release.set()
        await asyncio.sleep(0.2)
        assert await cache.get() == {"kaggle-han": {"status": "ok"}}
        assert len(calls) == 1

    asyncio.run(scenario())


def test_quota_cache_concurrent_cold_gets_share_one_read():
    calls = []

    def read():
        calls.append(1)
        time.sleep(0.1)
        return {"v": 1}

    async def scenario():
        cache = _QuotaCache(read, cold_wait=2.0)
        first, second = await asyncio.gather(cache.get(), cache.get())
        assert first == second == {"v": 1}
        assert len(calls) == 1

    asyncio.run(scenario())


def test_quota_cache_stale_value_served_while_refresh_runs():
    release = threading.Event()
    values = iter([{"v": 1}, {"v": 2}])

    def read():
        value = next(values)
        if value == {"v": 2}:
            release.wait(5)
        return value

    now = {"t": 1000.0}

    async def scenario():
        # cold_wait rộng cho lần đọc nguội đầu (máy tải nặng, to_thread chậm);
        # đường stale không chờ cold_wait nên khẳng định stale vẫn chặt.
        cache = _QuotaCache(read, ttl=10.0, cold_wait=5.0, clock=lambda: now["t"])
        assert await cache.get() == {"v": 1}
        now["t"] += 11.0                              # hết TTL, refresh chạy nền
        start = time.perf_counter()
        assert await cache.get() == {"v": 1}          # stale trả ngay
        assert time.perf_counter() - start < 1.0
        release.set()
        await asyncio.sleep(0.2)
        assert await cache.get() == {"v": 2}

    asyncio.run(scenario())


def test_quota_cache_cold_fast_failure_raises_for_caller_to_degrade():
    def read():
        raise RuntimeError("kaggle cli không chạy được")

    async def scenario():
        cache = _QuotaCache(read, cold_wait=2.0)
        with pytest.raises(RuntimeError):
            await cache.get()

    asyncio.run(scenario())


# ---------------------------------------------------------------- cards counting
def test_cards_count_task_states_and_ignore_strange_states():
    from poc.kaggle_worker.web.overview_api import _cards

    state = {"tasks": {"awaiting_approval": None},
             "spend": {"today_usd": 1.5, "month_usd": 9.0}}
    tasks = [{"state": s} for s in ("LEASED", "RUNNING", "RUNNING", "QUEUED",
                                    "COMPLETED", "FAILED", "STRANGE", "")]
    cards = asyncio.run(_cards(None, tasks, state))
    assert cards["running_tasks"] == 3 and cards["queued_tasks"] == 1
    assert cards["pending_approval"] is None and cards["note"] is not None
    assert cards["spend_today_usd"] == 1.5 and cards["spend_month_usd"] == 9.0


def test_cards_junk_task_entries_do_not_crash_count():
    from poc.kaggle_worker.web.overview_api import _cards

    state = {"tasks": {"awaiting_approval": 2},
             "spend": {"today_usd": 0.0, "month_usd": 0.0}}
    cards = asyncio.run(_cards(None, [42, "x", None, {"state": "RUNNING"},
                                      {"state": "QUEUED"}, {}], state))
    assert cards["running_tasks"] == 1 and cards["queued_tasks"] == 1
    assert cards["pending_approval"] == 2 and cards["note"] is None


# ---------------------------------------------------------------- monitor probe + normalize
def _monitor_site(tmp_path, gateway):
    from tests.poc.kaggle_worker.test_monitor_page import _make_site, signed_in

    probes = Probes(
        pg_uptime=lambda ctx: PgProbe(ok=False, error="connection refused"),
        run=lambda cmd, t: (2, "no response"),
        tcp=lambda host, port, timeout: (False, None),
        browser_missing=lambda: "Chromium của Playwright",
        user_count=lambda store: 1,
        list_documents=lambda state_dir: [])
    site = _make_site(tmp_path, probes=probes)
    site["ctx"].gateway = gateway
    signed_in(site)
    return site


def _gateway_service(site):
    response = site["client"].get("/api/monitor-page")
    assert response.status_code == 200, response.text
    return next(s for s in response.json()["services"] if s["id"] == "gateway")


def test_monitor_gateway_probe_retries_once_then_healthy(tmp_path):
    calls = {"status": 0}

    async def gateway(method, path, body):
        if path == "/status":
            calls["status"] += 1
            if calls["status"] == 1:
                raise TimeoutError("chậm quá 3s")
            return {"workers": [], "queued_jobs": 0, "running_jobs": 0}
        return {}

    site = _monitor_site(tmp_path, gateway)
    service = _gateway_service(site)
    assert service["status"] == "ok"
    assert calls["status"] == 2
    assert service["latency_ms"] is not None


def test_monitor_gateway_probe_down_after_retry_says_cause(tmp_path):
    calls = {"status": 0}

    async def gateway(method, path, body):
        if path == "/status":
            calls["status"] += 1
            raise ConnectionError("refused")
        return {}

    site = _monitor_site(tmp_path, gateway)
    service = _gateway_service(site)
    assert service["status"] == "down"
    assert calls["status"] == 2
    assert "đã thử lại 1 lần" in service["last_error"]["message"]
    assert service["detail"] == "không gọi được gateway /status"


def test_monitor_gateway_garbled_payload_is_down_not_500(tmp_path):
    async def gateway(method, path, body):
        if path == "/status":
            return ["không phải dict"]
        return {}

    site = _monitor_site(tmp_path, gateway)
    service = _gateway_service(site)
    assert service["status"] == "down"


def test_monitor_gateway_junk_workers_is_not_500(tmp_path):
    async def gateway(method, path, body):
        if path == "/status":
            return {"workers": 42, "queued_jobs": 0, "running_jobs": 0}
        return {}

    site = _monitor_site(tmp_path, gateway)
    service = _gateway_service(site)
    assert service["status"] == "ok"
    assert "0/0 worker sống" in service["detail"]


def test_normalize_service_non_finite_numbers_become_none():
    out = normalize_service({"id": "gateway", "status": "ok",
                             "latency_ms": math.inf, "uptime_ms": math.nan,
                             "last_error": None, "detail": "chạy"})
    assert out["latency_ms"] is None and out["uptime_seconds"] is None
    json.dumps(out, allow_nan=False)      # JSON hợp lệ cho trình duyệt
    out2 = normalize_service({"id": "postgres", "status": "ok",
                              "latency_ms": -math.inf, "uptime_ms": math.inf,
                              "last_error": None, "detail": ""})
    assert out2["latency_ms"] is None and out2["uptime_seconds"] is None


def test_normalize_service_missing_id_does_not_raise():
    out = normalize_service({"status": "down", "latency_ms": None,
                             "last_error": None, "detail": ""})
    assert out["id"] == "" and out["status"] == "error" and out["detail"]


# ---------------------------------------------------------------- poll V4-10 (A13)
def test_overview_single_poll_timer_drives_cards_and_main():
    """Hành vi poll V4-10 của Tổng quan, khóa theo bất biến chứ không theo
    chuỗi triển khai (bản cũ ghim ``3000 - (Date.now() - lastCardsAtRef…)``
    inline trong trang; lane U6 trích logic sang ``pollLogic.ts`` —
    single-flight + min-gap coalescer — nên test trích logic + đếm timer
    thay vì ghim chuỗi mã):

    1. Một bộ hẹn giờ duy nhất lái cả cards (mỗi tick 10s) lẫn dữ liệu
       chính (mỗi 3 tick = 30s); dữ liệu chính không có timer riêng.
       Hai setInterval riêng từng làm cards bị tải trùng cách nhau <1s
       (V4-7).
    2. Không poll chồng: mọi reload đi qua single-flight — gọi lúc đang
       bay chỉ xếp đúng một lần chạy nối đuôi, không request song song.
    3. Không ghi đè dữ liệu cũ lên mới: single-flight tuần tự hóa theo
       thứ tự bắt đầu; bộ gộp cards giữ khoảng cách tối thiểu 3s giữa
       hai lần tải (WS đến sớm thì hẹn tải bù đúng mốc 3s, không tải
       trùng). Hành vi thuần của hai primitive này được lái bằng đồng
       hồ giả trong ``web/tests/loading-poll-busy.test.ts`` (node --test).
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    api = (root / "web/src/pages/Overview.api.ts").read_text(encoding="utf-8")
    page = (root / "web/src/pages/Overview.tsx").read_text(encoding="utf-8")
    logic = (root / "web/src/pollLogic.ts").read_text(encoding="utf-8")
    util = (root / "web/src/util.ts").read_text(encoding="utf-8")

    def const_ms(src: str, name: str) -> int:
        m = re.search(rf"\b{name}\s*=\s*(\d+)", src)
        assert m, f"không trích được hằng {name}"
        return int(m.group(1))

    # --- 1. Một timer duy nhất lái cards + main -------------------------
    poll_ms = const_ms(api, "OVERVIEW_POLL_MS")
    main_ms = const_ms(api, "OVERVIEW_MAIN_POLL_MS")
    assert poll_ms == 10000 and main_ms == 30000
    assert main_ms % poll_ms == 0 and main_ms // poll_ms == 3

    # Đúng một setInterval chạy theo nhịp cards; nhịp chính không có
    # interval riêng (chỉ là bội số tick của timer duy nhất).
    assert page.count("}, OVERVIEW_POLL_MS)") == 1
    assert "}, OVERVIEW_MAIN_POLL_MS)" not in page
    # Dữ liệu chính nạp qua useLoad KHÔNG có `every` → useLoad không tạo
    # timer thứ hai cho chúng (util chỉ setInterval khi `every` có mặt).
    assert re.search(r"useLoad\(\s*getOverview\s*,\s*\[\]\s*\)", page)
    assert re.search(r"useLoad\(\s*getCards\s*,\s*\[\]\s*\)", page)
    assert "if (!every) return" in util
    # Số tick mỗi lần tải chính suy từ hai hằng (không ghim cứng 3), tick
    # nào cũng tải cards, đúng tick bội mới tải thêm dữ liệu chính; tab
    # ẩn thì tick bỏ qua; unmount dọn interval.
    assert re.search(
        r"ticksPerMain\s*=\s*[^\n;]*OVERVIEW_MAIN_POLL_MS[^\n;]*OVERVIEW_POLL_MS", page
    )
    assert "tick % ticksPerMain === 0" in page
    assert "fetchCards()" in page and "reloadOverview()" in page
    assert "document.visibilityState !== 'visible'" in page
    assert "clearInterval(id)" in page

    # --- 2+3. Không chồng, không ghi đè cũ: single-flight --------------
    # useLoad (dữ liệu chính + cards) và useDeferredLoad (dữ liệu phụ)
    # đều bọc fetch trong createSingleFlight; reload chỉ gọi flight.run().
    assert "createSingleFlight(fetchOnce)" in util
    assert "createSingleFlight(fetchOnce)" in page
    assert re.search(r"flightRef\.current!*\.run\(\)", util)
    # Ngữ nghĩa trích xuất: đang bay thì xếp hàng (queued) và trả chính
    # promise đang bay — không khởi request song song; vòng lặp chạy
    # đúng một lần nối đuôi rồi mới mở chốt.
    assert "queued = true" in logic and "return inflight" in logic
    assert "while (queued)" in logic

    # --- 3. Bộ gộp cards 3s: hẹn tải bù thay vì tải trùng ---------------
    # Trang nối coalescer thuần với cửa sổ 3s: tick poll đi fetchNow,
    # làm mới theo WS đi request (gộp), unmount dispose hẹn đang chờ.
    assert "createMinGapCoalescer" in page
    gap = re.search(r"minGapMs:\s*(\d+)", page)
    assert gap and int(gap.group(1)) == 3000
    assert re.search(r"fetchCards\s*=\s*useCallback\(\(\) => coalescerRef\.current!*\.fetchNow\(\)", page)
    assert re.search(r"fetchCardsCoalesced\s*=\s*useCallback\(\(\) => coalescerRef\.current!*\.request\(\)", page)
    assert "fetchCardsCoalesced()" in page and "reloadOverview()" in page
    assert ".dispose()" in page
    # Ngữ nghĩa trích xuất: chờ = cửa sổ − thời gian từ lần tải trước;
    # đang có hẹn chờ thì request sau gộp vào hẹn đó (không hẹn thêm);
    # fetchNow hủy hẹn chờ vì chính lần tải này đã thỏa yêu cầu; lúc tạo
    # coalescer tính là mốc tải đầu (khớp lần tải cards khi mount).
    assert re.search(r"minGapMs\s*-\s*\(now\(\)\s*-\s*lastFetchAt\)", logic)
    assert "if (timer !== null) return" in logic
    assert "let lastFetchAt = now()" in logic
    fetch_now = re.search(r"const fetchNow = \(\) => \{(.*?)\n  \}", logic, re.S)
    assert fetch_now and "cancelPending()" in fetch_now.group(1)
    # Triển khai inline cũ đã bị thay trọn, không còn nửa vời.
    assert "lastCardsAtRef" not in page
