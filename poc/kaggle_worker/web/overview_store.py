"""State cho trang Tổng quan (hub): chỉ đọc, không ghi, không gọi gateway.

Mọi số ở đây đều tính từ dữ liệu thật Kite đã lưu, không hard-code:

- chi hôm nay / tháng này: bảng ``spend`` trong ``<state>/spend.sqlite3``
  (cùng bảng ``SpendStore`` ở ``spend_ledger.py`` ghi; xem :func:`read_spend_rows`).
  Ngày/tháng theo UTC, giống ``SpendLedger`` (``relay.py`` ``_day``/``_month``
  dùng ``gmtime``): "hôm nay" là ngày UTC hiện tại, "tháng này" là tháng UTC
  hiện tại. Một dòng chi chỉ tính khi ``worker`` là chuỗi và ``usd``/``ts``
  là số — cùng luật lọc ``SpendLedger.__init__`` dùng. Khi đọc
  ``spend.sqlite3`` ra rỗng (file chưa có vì gateway chưa chạy lần nào với
  ``SpendStore``, hoặc file hỏng/không đọc được, hoặc store chưa có dòng
  nào), đọc các dòng ``spend`` trong journal làm dự phòng — cùng quy ước
  ``secretary.py: _read_spend_records`` ("SpendStore trước, journal sau");
  store đã có dòng thì chỉ đọc store, không cộng thêm journal (tránh đếm
  trùng: gateway đã import journal vào store đúng một lần qua
  ``import_journal_once``, và journal không còn ai ghi dòng spend mới nên
  dòng dự phòng không thể trùng với dòng store đã có).
  Mốc giờ xếp chi vào ngày/tháng là ``spend_now`` (mặc định = ``now``):
  router truyền đồng hồ của ``SpendLedger`` vào đây vì sổ chi có đồng hồ
  riêng (``relay.SpendLedger.clock``) — ở production nó cũng là
  ``time.time`` như đồng hồ app, chỉ khác nhau khi test giả đồng hồ app.
- chi theo hãng tháng này: cộng các dòng chi tháng UTC hiện tại theo hãng của
  worker. Hãng lấy từ :func:`brands_from_config` (dùng ``workers.brand_for`` —
  suy ra từ ``config.yaml``, không lưu trong config), không đoán từ tên worker.
  Chỉ hãng nào có chi tháng này > 0 mới liệt kê, xếp theo chi giảm dần.
- task đang chạy / chờ hàng / chờ duyệt: bảng ``tasks`` của scheduler store
  (``store.py``). Đang chạy = ``LEASED`` hoặc ``RUNNING`` (``RUNNING`` không
  phải state store ghi, nhưng một dòng seed/demo có thể mang nó — cùng luật
  ``web/app.py: task_activity`` dùng); chờ hàng = ``QUEUED``; chờ duyệt =
  số patch chờ duyệt, đếm từ ``needs_decision.scan_needs_decision`` loại
  ``patch_awaiting`` (task ``COMPLETED`` còn file ``result.patch`` chưa
  áp/commit). Khi không có journal/state_dir để quét patch thì
  ``awaiting_approval`` là ``None`` (không biết, không phải 0).
- quota GPU Kaggle: tổng ``run_s`` trong ``journal/gateway.jsonl`` của từng
  worker Kaggle trong cửa sổ 7 ngày lăn (``now - 7*86400`` tới ``now``).
  Cùng luật ``web/monitor.py: _kaggle_used_seconds``: chỉ dòng nào có ``ts``
  số và nhỏ hơn đầu cửa sổ mới bị loại; dòng không có ``ts`` dùng được vẫn
  tính (không lặng lẽ bỏ usage). Khác monitor ở một điểm: dòng có ``run_s``
  không phải số (chuỗi, bool, list — journal hỏng kiểu) thì store bỏ qua
  thay vì cộng thẳng như monitor (``run_s or 0`` sẽ vỡ ``TypeError`` và làm
  sập cả trang Tổng quan); monitor.py giữ nguyên, không sửa ở lane này.
  Đối chiếu với ``quota_gpu_seconds`` trong
  config của worker đó (mặc định Kaggle 30 giờ/tuần = 108000 giây).
  Đây là "đã dùng" theo nhật ký; kiểm tra quota trên trang Kaggle
  (``ctx.quota()`` qua ``doctor.gpu_quota``) là một nguồn khác, vẫn giữ
  nguyên ở ``/api/overview`` và không bị thay ở đây.
- sự kiện mới: tối đa 14 dòng mới nhất trong ``journal/gateway.jsonl``
  (thứ tự file = thứ tự ghi = thứ tự thời gian; lấy 14 dòng cuối, đảo
  mới-nhất-trước). Dòng hỏng trong file JSONL đã bị ``journal.read_jsonl``
  bỏ qua từ trước.
- trạng thái văn phòng 3D: đọc từ ``/status`` của gateway (do caller lấy và
  truyền vào dưới dạng dict, module này không gọi gateway). Mỗi worker:
  ``alive`` và ``busy`` -> ``busy``; ``alive`` và không ``draining`` ->
  ``idle``; ``draining`` -> ``starting``; còn lại -> ``off``. Đây là cùng
  luật ``web/src/pages/Overview.tsx: officeWorker`` trừ hai thứ ``/status``
  không có: state ``error`` (cần thông tin launch từ ``worker_rows``) và
  pha khởi động (cần ``start.state``) — module này không bịa hai thứ đó.
  Agent trưởng: ``busy`` khi gateway đang chạy ít nhất một job
  (``running_jobs > 0``); đó là phía gateway thấy được. OpenCode có đang
  bận chat hay không (``/api/chat/info``) là nguồn riêng, không nằm ở đây.
  Hàng đợi: ``queued_jobs`` / ``running_jobs`` từ ``/status`` y nguyên.

Module này không sửa file chung nào (``web/db.py``, ``store.py``,
``spend_ledger.py``, ``monitor.py`` chỉ được đọc để lấy đúng luật tính),
không chạm state demo, không ghi file nào.
"""

from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Mapping

KAGGLE_WINDOW_SECONDS = 7 * 86400
MAX_EVENTS = 14
RUNNING_STATES = ("LEASED", "RUNNING")
QUEUED_STATES = ("QUEUED",)


def _day(ts: float) -> str:
    """Ngày UTC của một timestamp — cùng luật ``relay.py: _day`` (``gmtime``)."""
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _month(ts: float) -> str:
    """Tháng UTC của một timestamp — cùng luật ``relay.py: _month`` (``gmtime``)."""
    return time.strftime("%Y-%m", time.gmtime(ts))


def _pct(spent: float, cap: float | None) -> float | None:
    """Spent làm phần trăm của cap, một số lẻ; None khi không có cap dùng được."""
    if cap is None or cap <= 0:
        return None
    return round(spent / cap * 100, 1)


# ------------------------------------------------------------------ spend (spend.sqlite3)
def _valid_spend_rows(records: Any) -> list[dict[str, Any]]:
    """Chỉ giữ dòng chi có ``worker`` chuỗi và ``usd``/``ts`` là số dùng được.

    Cùng luật lọc ``SpendLedger`` dùng: số không hữu hạn không phải tiền
    (NaN/Infinity làm hỏng tổng và JSON), chi âm không phải khoản hoàn
    (kẹp về 0 như sổ chi), và ``ts`` mà ``gmtime`` không biểu diễn được
    thì không xếp vào ngày/tháng nào được. Dùng chung cho cả dòng đọc từ
    ``spend.sqlite3`` lẫn dòng dự phòng đọc từ journal (A8, Pha 4).
    """
    out: list[dict[str, Any]] = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        worker, usd, ts = record.get("worker"), record.get("usd"), record.get("ts")
        if not (isinstance(worker, str) and worker
                and isinstance(usd, (int, float)) and not isinstance(usd, bool)
                and isinstance(ts, (int, float)) and not isinstance(ts, bool)
                and math.isfinite(usd) and math.isfinite(ts)):
            continue
        try:
            _day(float(ts))
        except (OverflowError, ValueError, OSError):
            continue
        out.append({"worker": worker, "usd": max(float(usd), 0.0), "ts": float(ts)})
    return out


def read_spend_rows(spend_path: str | Path) -> list[dict[str, Any]]:
    """Mọi dòng chi trong ``spend.sqlite3``, chỉ đọc.

    Mở bằng URI ``mode=ro`` nên file không tồn tại thì trả [] chứ không tạo
    file mới (``SpendStore`` thì tạo). Bảng thiếu hoặc lỗi đọc cũng trả []:
    trang Tổng quan hiện "chưa có chi" thay vì vỡ. Dòng nào thiếu
    ``worker``/``usd``/``ts`` đúng kiểu thì bỏ, như ``SpendLedger``.
    """
    path = Path(spend_path)
    if not path.is_file():
        return []
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            rows = db.execute(
                "SELECT worker, usd, ts FROM spend ORDER BY ts, rowid"
            ).fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return []
    return _valid_spend_rows(
        {"worker": worker, "usd": usd, "ts": ts} for worker, usd, ts in rows
    )


def spend_totals(rows: list[dict[str, Any]], now: float) -> dict[str, float]:
    """(chi hôm nay, chi tháng này) theo ngày/tháng UTC — cộng mọi worker."""
    today, month = _day(now), _month(now)
    today_usd = round(sum(r["usd"] for r in rows if _day(r["ts"]) == today), 4)
    month_usd = round(sum(r["usd"] for r in rows if _month(r["ts"]) == month), 4)
    return {"today_usd": today_usd, "month_usd": month_usd}


def brands_from_config(config: Any) -> dict[str, str]:
    """Worker id -> hãng, suy ra từ config (``workers.brand_for``).

    Import lười: hàm thuần khác trong module này không cần ``workers``/``relay``.
    """
    from .workers import brand_for

    return {p.effective_worker_id: brand_for(p) for p in config.providers}


def spend_by_brand(
    rows: list[dict[str, Any]], brand_of: Mapping[str, str], now: float
) -> list[dict[str, Any]]:
    """Chi tháng UTC hiện tại cộng theo hãng, giảm dần; chỉ hãng có chi > 0.

    Dòng chi của worker không có trong ``brand_of`` (worker đã xóa khỏi
    config nhưng chi cũ còn trong ledger) gom vào hãng ``"Đã xóa"`` để tổng
    theo hãng vẫn khớp tổng tháng — không lặng lẽ mất tiền.
    """
    month = _month(now)
    by_brand: dict[str, dict[str, float]] = {}
    for row in rows:
        if _month(row["ts"]) != month:
            continue
        brand = brand_of.get(row["worker"], "Đã xóa")
        entry = by_brand.setdefault(brand, {"today_usd": 0.0, "month_usd": 0.0})
        entry["month_usd"] += row["usd"]
        if _day(row["ts"]) == _day(now):
            entry["today_usd"] += row["usd"]
    out = [
        {
            "brand": brand,
            "today_usd": round(v["today_usd"], 4),
            "month_usd": round(v["month_usd"], 4),
        }
        for brand, v in by_brand.items()
        if round(v["month_usd"], 4) > 0
    ]
    out.sort(key=lambda item: (-item["month_usd"], item["brand"]))
    return out


# ------------------------------------------------------------------ tasks (scheduler store)
def task_counts(
    scheduler_store: Any,
    *,
    journal: Any = None,
    state_dir: str | Path | None = None,
    ledger: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Số task theo state, đang chạy, chờ hàng, chờ duyệt (patch).

    ``scheduler_store`` chỉ cần ``list_tasks()`` (``store.py``). Chờ duyệt
    đếm từ ``needs_decision.scan_needs_decision`` loại ``patch_awaiting``;
    cần cả ``journal`` và ``state_dir`` mới quét được — thiếu một trong hai
    thì ``awaiting_approval`` là None (không biết), không phải 0.
    """
    tasks = scheduler_store.list_tasks() if scheduler_store is not None else []
    counts: dict[str, int] = {}
    for task in tasks:
        state = str(task.get("state") or "")
        counts[state] = counts.get(state, 0) + 1
    awaiting: int | None = None
    if journal is not None and state_dir is not None:
        from ..needs_decision import scan_needs_decision

        items = scan_needs_decision(
            scheduler_store,
            journal,
            state_dir,
            ledger,
            caps=None,
            clock=lambda: now if now is not None else time.time(),
        )
        awaiting = sum(1 for item in items if item.get("kind") == "patch_awaiting")
    return {
        "counts": counts,
        "running": sum(counts.get(s, 0) for s in RUNNING_STATES),
        "queued": sum(counts.get(s, 0) for s in QUEUED_STATES),
        "awaiting_approval": awaiting,
    }


# ------------------------------------------------------------------ Kaggle GPU (gateway.jsonl)
def _kaggle_used_seconds(journal: Any, worker_id: str, since: float) -> float:
    """GPU giây một worker Kaggle đã dùng từ ``since`` — luật ``monitor.py``.

    Cộng ``run_s`` của dòng gateway có ``worker`` đúng id; chỉ dòng có ``ts``
    số và nhỏ hơn ``since`` mới bị loại, dòng không có ``ts`` vẫn tính.
    Dòng có ``run_s`` không phải số thì bỏ qua (không cộng, không vỡ):
    khác ``monitor._kaggle_used_seconds`` ở đúng điểm này — monitor cộng
    thẳng ``run_s or 0`` nên một dòng ``run_s`` chuỗi sẽ ``TypeError``.
    """
    total = 0.0
    for record in journal.read("gateway"):
        if record.get("worker") != worker_id:
            continue
        ts = record.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) \
                and (not math.isfinite(ts) or ts < since):
            continue
        run_s = record.get("run_s")
        if isinstance(run_s, bool) or not isinstance(run_s, (int, float)) \
                or not math.isfinite(run_s):
            continue
        total += run_s
    return round(total, 1)


def _is_kaggle(provider: Any) -> bool:
    """Worker Kaggle = adapter ``pull`` (cùng luật ``workers.kind_of``)."""
    return getattr(provider, "adapter", None) == "pull"


def kaggle_gpu(journal: Any, config: Any, now: float) -> dict[str, Any]:
    """Quota GPU Kaggle từng worker + tổng, từ ``gateway.jsonl`` 7 ngày lăn.

    Worker Kaggle không có trong config thì không liệt kê (quota của nó nằm
    trong config). Không có worker Kaggle nào: danh sách rỗng, tổng 0.
    """
    since = now - KAGGLE_WINDOW_SECONDS
    workers: list[dict[str, Any]] = []
    if config is not None and journal is not None:
        for provider in config.providers:
            if not _is_kaggle(provider):
                continue
            wid = provider.effective_worker_id
            quota = int(getattr(provider, "quota_gpu_seconds", 0) or 0)
            used = _kaggle_used_seconds(journal, wid, since)
            workers.append(
                {
                    "worker_id": wid,
                    "quota_gpu_seconds": quota,
                    "used_gpu_seconds": used,
                    "remaining_gpu_seconds": round(quota - used, 1),
                    "pct_used": _pct(used, quota if quota > 0 else None),
                }
            )
    workers.sort(key=lambda w: w["worker_id"])
    return {
        "workers": workers,
        "total_used_gpu_seconds": round(sum(w["used_gpu_seconds"] for w in workers), 1),
        "total_quota_gpu_seconds": sum(w["quota_gpu_seconds"] for w in workers),
        "window_seconds": KAGGLE_WINDOW_SECONDS,
    }


# ------------------------------------------------------------------ events (gateway.jsonl)
def recent_events(journal: Any, limit: int = MAX_EVENTS) -> list[dict[str, Any]]:
    """Tối đa ``limit`` dòng mới nhất trong ``gateway.jsonl``, mới-nhất-trước.

    Chỉ giữ trường trang hub hiển thị (thời gian, worker, model, tag, kết quả,
    giây chạy/chờ, lỗi); prompt/answer không có trong journal nên không lộ.
    """
    if journal is None:
        return []
    # limit kẹp 1..50 ngay tại store: ``[-0:]`` là toàn bộ danh sách, nên
    # limit 0/âm ở bất kỳ caller nào cũng trả không giới hạn (A8).
    limit = max(1, min(int(limit), 50)) if isinstance(limit, (int, float)) \
        and not isinstance(limit, bool) and math.isfinite(limit) else MAX_EVENTS
    records = journal.read("gateway")[-limit:]

    def _num(value: Any) -> float | None:
        return (float(value) if isinstance(value, (int, float))
                and not isinstance(value, bool) and math.isfinite(value) else None)

    def _text(value: Any) -> str | None:
        return value if isinstance(value, str) else None

    events: list[dict[str, Any]] = []
    for record in reversed(records):
        if not isinstance(record, dict):
            continue
        events.append(
            {
                "ts": _num(record.get("ts")),
                "at": _text(record.get("at")),
                "worker": _text(record.get("worker")),
                "model": _text(record.get("model")),
                "tag": _text(record.get("tag")),
                "outcome": _text(record.get("outcome")),
                "run_s": _num(record.get("run_s")),
                "queue_s": _num(record.get("queue_s")),
                "error": str(record.get("error") or "")[:300] or None,
            }
        )
    return events


# ------------------------------------------------------------------ office 3D (gateway /status)
def _job_count(value: Any) -> int:
    """Một số đếm job từ gateway: số thật (kể cả chuỗi số) giữ nguyên, giá
    trị hỏng (chuỗi chữ, list, bool, vô hạn) thành 0 — ``int("abc")`` ném
    ValueError thành 500 ở /api/overview/summary (U5 Pha 4)."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value)) if value == value and value not in (float("inf"), float("-inf")) else 0
    if isinstance(value, str):
        try:
            return max(0, int(float(value)))
        except ValueError:
            return 0
    return 0


def office_state(gateway_status: dict[str, Any] | None) -> dict[str, Any]:
    """Trạng thái văn phòng 3D từ ``/status`` của gateway (dict đã lấy sẵn).

    ``gateway_status`` None = gateway không trả lời: ``gateway_up`` False,
    không worker nào, hàng đợi 0 (không đoán số).
    """
    if not isinstance(gateway_status, dict) or not gateway_status:
        return {
            "gateway_up": False,
            "workers": [],
            "queue": {"queued_jobs": 0, "running_jobs": 0},
            "lead_agent": {
                "state": "idle",
                "busy": False,
                "running_jobs": 0,
                "queued_jobs": 0,
            },
        }
    queued = _job_count(gateway_status.get("queued_jobs"))
    running_jobs = _job_count(gateway_status.get("running_jobs"))
    workers: list[dict[str, Any]] = []
    raw_workers = gateway_status.get("workers")
    for seen in raw_workers if isinstance(raw_workers, list) else []:
        if not isinstance(seen, dict):
            continue
        alive, busy = bool(seen.get("alive")), bool(seen.get("busy"))
        draining = bool(seen.get("draining"))
        state = (
            "busy"
            if alive and busy
            else "idle"
            if alive and not draining
            else "starting"
            if draining
            else "off"
        )
        workers.append(
            {
                "id": seen.get("worker_id"),
                "state": state,
                "alive": alive,
                "busy": busy,
                "running": _job_count(seen.get("running")),
                "slots": seen.get("slots"),
                "loaded_model": seen.get("loaded_model"),
                "draining": draining,
                "seconds_since_heartbeat": seen.get("seconds_since_heartbeat"),
            }
        )
    return {
        "gateway_up": True,
        "workers": workers,
        "queue": {"queued_jobs": queued, "running_jobs": running_jobs},
        "lead_agent": {
            "state": "busy" if running_jobs > 0 else "idle",
            "busy": running_jobs > 0,
            "running_jobs": running_jobs,
            "queued_jobs": queued,
        },
    }


# ------------------------------------------------------------------ hub payload
METHODS = {
    "spend": "Cộng bảng spend trong spend.sqlite3 theo ngày/tháng UTC (relay._day/_month, gmtime; mốc giờ xếp ngày/tháng là đồng hồ của SpendLedger); file chưa có thì đọc dòng spend trong journal làm dự phòng; nguồn: SpendStore.",
    "spend_by_brand": "Cộng chi tháng UTC theo hãng từ brand_for(config.yaml); worker đã xóa khỏi config gom vào 'Đã xóa'; chỉ hãng chi > 0.",
    "tasks": "Đếm bảng tasks của scheduler store theo state (LEASED/RUNNING = đang chạy, QUEUED = chờ hàng); chờ duyệt = patch_awaiting từ needs_decision.scan_needs_decision.",
    "kaggle_gpu": "Cộng run_s trong journal/gateway.jsonl của từng worker Kaggle trong 7 ngày lăn (luật monitor._kaggle_used_seconds); quota từ config.quota_gpu_seconds.",
    "events": "14 dòng cuối journal/gateway.jsonl, mới-nhất-trước; chỉ giữ trường hiển thị.",
    "office": "Từ dict /status của gateway (caller lấy sẵn): worker busy/idle/starting/off, hàng đợi queued/running_jobs, agent trưởng busy khi running_jobs > 0.",
}


def build_overview_state(
    *,
    spend_path: str | Path,
    journal: Any,
    scheduler_store: Any,
    config: Any = None,
    gateway_status: dict[str, Any] | None = None,
    state_dir: str | Path | None = None,
    ledger: Any = None,
    now: float | None = None,
    spend_now: float | None = None,
) -> dict[str, Any]:
    """Toàn bộ state trang Tổng quan cần, tính từ dữ liệu thật (chỉ đọc).

    ``now`` mặc định là ``time.time()``; truyền vào để test/kiểm chứng lặp
    lại được. ``config`` None thì không có hãng lẫn quota Kaggle (các mục đó
    rỗng), các số còn lại vẫn tính được. ``spend_now`` là mốc giờ xếp chi
    vào ngày/tháng UTC (mặc định = ``now``); router truyền đồng hồ của
    ``SpendLedger`` vào đây. Khi ``spend.sqlite3`` đọc ra rỗng (chưa có
    file, file hỏng, hoặc store chưa có dòng nào), các dòng ``spend`` trong
    journal được dùng làm dự phòng (xem đầu module); store đã có dòng thì
    chỉ đọc store.
    """
    moment = time.time() if now is None else now
    spend_moment = moment if spend_now is None else spend_now
    rows = read_spend_rows(spend_path)
    if not rows and journal is not None:
        try:
            rows = _valid_spend_rows(journal.read("spend"))
        except Exception:
            rows = []
    brand_of = brands_from_config(config) if config is not None else {}
    return {
        "gateway_up": isinstance(gateway_status, dict),
        "spend": spend_totals(rows, spend_moment),
        "spend_by_brand": spend_by_brand(rows, brand_of, spend_moment),
        "tasks": task_counts(
            scheduler_store,
            journal=journal,
            state_dir=state_dir,
            ledger=ledger,
            now=moment,
        ),
        "kaggle_gpu": kaggle_gpu(journal, config, moment),
        "events": recent_events(journal),
        "office": office_state(gateway_status),
        "methods": dict(METHODS),
    }
