"""HTTP API riêng cho trang Chat (lane BE, chương trình code thật UI Kite).

Mounted by the integration wave into ``create_app`` (``web/app.py``) as::

    from .chat_api import create_router as create_chat_router
    app.include_router(create_chat_router(ctx, auth, audit))

next to the schedules/secretary/workspace routers, BEFORE the ``/{path:path}``
catch-all. This module never touches ``app.py`` itself.

TÁI DÙNG — không bịa endpoint, không trùng route đã có trong ``app.py``:

* list/tạo session theo môi trường, chuyển session (chỉ Default -> env repo,
  1 chiều, 409 nếu sai), archive, delete XÓA CỨNG (3d: row + thư mục phiên +
  bản sao repo, task gỡ liên kết, còn task QUEUED/LEASED thì 409), lịch sử
  chuyển: ``app.py`` ``/api/chat/sessions*`` — KHÔNG có ở đây.
* gửi tin / dừng / đọc lịch sử OpenCode: ``app.py`` ``/api/opencode/*`` theo
  allowlist ``OPENCODE_ROUTES``. Router này chỉ thêm lớp vỏ theo
  ``kite_session_id`` (``/messages``, ``/prompt``, ``/stop``): session
  OpenCode phải nằm trong thư mục của đúng session Kite đó (kỷ luật giống
  ``secretary_api``), không tạo đường mới tới OpenCode.
* danh sách worker: ``app.py`` ``GET /api/workers`` qua
  ``web/workers.worker_rows``. Router này tái dùng đúng hàm đó và chỉ thêm
  ngữ nghĩa ready theo tên worker.
* lịch chạy kế hoạch: ``schedules.ScheduleStore`` (cùng file
  ``scheduler.sqlite3`` như ``schedules_api``); file kế hoạch ``.md`` mới
  nằm ở ``<state_dir>/chat-plans/`` — kho mới do router này sở hữu, vì code
  thật chưa có nơi nào lưu kế hoạch ``.md`` của trang Chat.
* báo cáo thư ký 00:00: ``secretary.list_reports`` / ``load_report`` — bản
  alias mỏng dưới ``/api/chat/secretary/...`` để trang Chat chỉ gọi một
  prefix; route gốc vẫn ở ``secretary_api``.
* D2 (mã xác nhận 1 lần cho apply/commit): ĐÃ CÓ trong code thật —
  ``app.py`` ``POST /api/tasks/{id}/apply`` và ``.../commit`` nhận
  ``confirmation_code``; ``confirm.py`` cấp mã ``secrets.token_urlsafe(18)``,
  TTL 15 phút (``CODE_TTL_SECONDS = 900``), gắn ``(action, task_id,
  patch_sha256)``, dùng 1 lần, chỉ lưu SHA-256 của mã. Router này KHÔNG
  thêm endpoint apply/commit mới (không nhân đôi đường đổi repo thật); nó
  chỉ thêm ``GET /api/chat/d2/{task_id}`` (chỉ đọc) để trang Chat biết khi
  nào hiện ô nhập mã: patch đã có chưa, hash patch, web đã bật cấp mã chưa.

NGỮ CẢNH 3 TẦNG (``GET .../context``):

* Tầng 1 repo: file ``.kite.md`` ở gốc repo của môi trường (đọc nguyên văn,
  cắt ở 100.000 ký tự như ``env_context.AGENTS_MD_MAX_CHARS``). Code thật
  CHƯA có ``.kite.md`` ở đâu cả — đây là lần đầu nó được đọc.
* Tầng 2 session: file trong ``<state>/chat-sessions/<id>/`` (``AGENTS.md``
  do ``app.py`` ghi lúc tạo session + danh sách file).
* Tầng 3 task: task có ``chat_session_id`` bằng session này trong
  ``SQLiteSchedulerStore.list_tasks()``.
* Token là ƯỚC TÍNH ``ceil(ký tự / 4)`` (ghi rõ trong response), trần 32.000.
  Skill chắt lọc/tóm tắt ngữ cảnh (đã duyệt thiết kế 29/11: lọc phần liên
  quan, tóm tắt, cắt phần ít liên quan nhất khi vượt trần) CHƯA CÓ trong
  code thật — endpoint trả ``distillation: {"available": false, ...}`` và
  KHÔNG giả vờ đã tóm tắt: tầng 1 hiện là nguyên văn ``.kite.md``.

Lựa chọn Agent trưởng lưu trong bảng ``chat_session_lead`` của
``scheduler.sqlite3`` (``chat_store.ChatStore``: worker phải đã đăng ký +
đang bật, model phải nằm trong ``model_ids_json`` của worker) — không còn
file ``lead-agent.json`` trong thư mục session. Ngữ cảnh 3 tầng thì KHÔNG
nối sang ``chat_store.measure_context`` (tập dữ liệu khác: router đo trên
``.kite.md`` (cắt 100.000 ký tự) / ``AGENTS.md`` của session / dòng
``task_id state goal``, còn store đo trên toàn bộ file text trong thư mục
session và toàn bộ ``payload_json``), nhưng PHÉP ĐO thì thống nhất:
cả hai dùng ``ceil(chars / 4)`` — router dùng lại ``chat_store.estimate_tokens``
(quyết định của lane chat-syn, REDO-100 batch 8 rev: ceil không bao giờ ước
thiếu so với trần 32.000, floor thì thiếu tới 1 token/tầng).

Chỗ nào chưa có dữ liệu thật thì response ghi rõ (``present: false`` kèm
``note``), KHÔNG bịa số.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from .. import secretary as sec
from ..schedules import ScheduleStore
from ..store import SQLiteSchedulerStore, StoreError
from .chat_store import ChatStore, estimate_tokens, list_secretary_reports, load_secretary_report
from .workers import worker_rows as _worker_rows

CONTEXT_TOKEN_CAP = 32_000       # trần ngữ cảnh mỗi task, theo thiết kế đã duyệt 29/11
KITE_MD_MAX_CHARS = 100_000      # như env_context.AGENTS_MD_MAX_CHARS
PLAN_MAX_CHARS = 200_000
_SID = r"[A-Za-z0-9_-]{1,80}"
_PLAN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}\.md$")
PROMPT_REPLY_TIMEOUT = 5.0       # như secretary_api: chờ tối đa 5s rồi để UI poll lịch sử


def _estimate_tokens(text: str) -> int:
    """Ước tính token bằng ceil(ký tự / 4) — dùng lại ``chat_store.estimate_tokens``.

    Một phép đo duy nhất cho cả router lẫn store (quyết định chat-syn):
    ceil không ước thiếu so với trần 32.000. KHÔNG phải đếm tokenizer thật.
    """
    return estimate_tokens(len(text))


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(400, "body phải là JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "body phải là một object JSON")
    return body


def _check_session_id(kite_session_id: str) -> str:
    if not re.fullmatch(_SID, kite_session_id or ""):
        raise HTTPException(400, "id session không hợp lệ")
    return kite_session_id


def create_router(
    ctx: Any,
    auth: Callable[[Request], Any],
    audit: Callable[..., None],
    *,
    store_factory: Callable[[], Any] | None = None,
    worker_source: Callable[[], Any] | None = None,
    opencode_call: Callable[..., Any] | None = None,
    schedule_store: ScheduleStore | None = None,
    chat_store_factory: Callable[[], Any] | None = None,
) -> APIRouter:
    """Build the Chat router.

    ``store_factory`` / ``worker_source`` / ``opencode_call`` /
    ``schedule_store`` are injectable for tests; in production they wire to
    the real ``ctx`` (scheduler store, gateway + ``worker_rows``, OpenCode
    server, ``ScheduleStore`` on ``scheduler.sqlite3``). ``chat_store_factory``
    builds the ``ChatStore`` holding the lead-agent choice (same
    ``scheduler.sqlite3`` file); tests inject one bound to the same file as
    their scheduler store.
    """
    router = APIRouter()
    state_dir = Path(ctx.state_dir)

    # ------------------------------------------------------------------ helpers
    def scheduler_store():
        """The scheduler SQLite store, exactly like ``app.py``'s closure."""
        if store_factory is not None:
            return store_factory()
        try:
            ops = ctx.ops()
        except Exception:  # noqa: BLE001 - config hỏng không được khóa sổ phiên (A6/D13)
            ops = getattr(ctx, "_ops", None)
        factory = getattr(ops, "_store", None) if ops is not None else None
        if factory is None:
            if ops is not None:
                raise HTTPException(501, "scheduler store chưa sẵn sàng cho session chat")
            return SQLiteSchedulerStore(state_dir / "scheduler.sqlite3")
        return factory()

    def session_dir(kite_session_id: str) -> Path:
        return state_dir / "chat-sessions" / kite_session_id

    def plans_dir() -> Path:
        return state_dir / "chat-plans"

    def _schedules() -> ScheduleStore:
        if _sched_holder.get("store") is None:
            _sched_holder["store"] = (schedule_store if schedule_store is not None
                                      else ScheduleStore(state_dir / "scheduler.sqlite3"))
        return _sched_holder["store"]

    _sched_holder: dict[str, Any] = {}

    def _chat_store() -> ChatStore:
        """The ChatStore holding the lead-agent choice (same scheduler file
        as the scheduler store, like ``_schedules`` above)."""
        if _chat_holder.get("store") is None:
            _chat_holder["store"] = (chat_store_factory() if chat_store_factory is not None
                                     else ChatStore(state_dir / "scheduler.sqlite3"))
        return _chat_holder["store"]

    _chat_holder: dict[str, Any] = {}

    def _lead_error(exc: StoreError) -> HTTPException:
        """A ChatStore refusal as an HTTP status: an unknown session/worker
        is a 404, a disabled/archived one a 409."""
        message = str(exc)
        if "does not exist" in message or "is not registered" in message:
            return HTTPException(404, message)
        return HTTPException(409, message)

    def require_session(kite_session_id: str) -> dict[str, Any]:
        with scheduler_store() as store:
            row = store.get_chat_session(kite_session_id)
        if row is None:
            raise HTTPException(404, "không có session chat này")
        return row

    def require_active_session(kite_session_id: str) -> dict[str, Any]:
        row = require_session(kite_session_id)
        if row.get("status") != "active":
            raise HTTPException(409, "session đã lưu trữ hoặc đã xóa")
        return row

    def env_repo_path(environment_id: str) -> str | None:
        """Local path of an environment's repo, or None (Default / unknown)."""
        if not environment_id or environment_id == "default":
            return None
        try:
            rows = ctx.store.repo_rows()
        except Exception:  # noqa: BLE001 - no web store must not break context
            return None
        for repo in rows:
            if str(repo.get("id")) == str(environment_id):
                return repo.get("path") or None
        return None

    async def worker_list() -> tuple[bool, list[dict[str, Any]]]:
        """``(gateway_up, worker_rows)`` — injected in tests, real in production."""
        if worker_source is not None:
            return await worker_source()
        try:
            from .app import GatewayDown  # noqa: PLC0415 - lazy: app imports this module
        except ImportError:  # pragma: no cover - app.py always exists in production
            GatewayDown = Exception  # type: ignore[assignment, misc]
        try:
            status = await ctx.gateway("GET", "/status", None)
            gateway_up = True
        except GatewayDown:
            status, gateway_up = None, False
        from ..browser import auto_click_on

        try:
            config = ctx.config()
        except Exception:  # noqa: BLE001 - config hỏng là trạng thái config_error
            # Danh sách worker không khẳng định được khi config không đọc
            # được: suy giảm thành rỗng thay vì 400 cả lead-agents (A6/D13).
            # Cổng config_error của prompt/tạo phiên đọc config riêng nên
            # taxonomy không đổi.
            return False, []
        rows = _worker_rows(config, status, ctx.ledger(),
                            lambda wid: auto_click_on(state_dir, wid))
        return gateway_up, rows

    def _opencode(method: str, path: str, *, json_body: dict | None = None,
                  params: dict | None = None):
        """One OpenCode call; injected in tests, real (like secretary_api) otherwise."""
        if opencode_call is not None:
            return opencode_call(method, path, json_body=json_body, params=params)
        return _call_opencode(ctx, method, path, json_body=json_body, params=params)

    async def _chat_blocked() -> HTTPException | None:
        """409 khi chat chưa bắt đầu được (cùng taxonomy với
        ``app._chat_not_ready`` / ``/api/chat/info``): gửi tin lúc chưa có
        worker/gateway chưa nạp/gateway sập/config hỏng phải bị từ chối
        đúng lý do thay vì để OpenCode nhận rồi chết ở lượt gọi model
        (V1-9b). Đọc qua ``worker_list()`` — seam sẵn có của router (config
        + gateway /status gộp thành hàng worker) — nên test tiêm
        worker_source vẫn đi đúng đường này. OpenCode không nghe cổng
        không thuộc cổng này: đường gọi OpenCode tự trả 502 đúng nghĩa."""
        from ..config import ConfigError

        if worker_source is None:
            # Đọc config trước như app._chat_not_ready: mọi lỗi đọc config
            # (ConfigError, file mất, file không phải UTF-8, YAML hỏng —
            # load_config chỉ bọc JSON/OSError thành ConfigError) đều là
            # config_error. Thiếu bước này, config hỏng kiểu
            # UnicodeDecodeError/YAMLError rơi vào nhánh gateway_down ở
            # dưới và lệch taxonomy với /api/chat/info (A6/D6). ctx.config
            # có cache theo mtime nên lần đọc trong worker_list không tốn
            # thêm.
            try:
                ctx.config()
            except Exception as exc:  # noqa: BLE001 - config hỏng là trạng thái
                return HTTPException(409, f"không đọc được cấu hình Kite ({type(exc).__name__}): "
                                          "kiểm tra lại cấu hình worker rồi thử lại")
        try:
            gateway_up, rows = await worker_list()
        except (ConfigError, FileNotFoundError) as exc:
            # FileNotFoundError: file config mất hẳn (ctx.config stat
            # trước load_config) — vẫn là lỗi cấu hình, không phải gateway.
            return HTTPException(409, f"không đọc được cấu hình Kite ({type(exc).__name__}): "
                                      "kiểm tra lại cấu hình worker rồi thử lại")
        except Exception:  # noqa: BLE001 - gateway lỗi ngoài GatewayDown vẫn là gateway_down
            return HTTPException(409, "gateway không trả lời: khởi động lại Kite rồi thử lại")
        models = {model for row in rows if row.get("enabled")
                  for model in (row.get("models") or [])}
        if not models:
            return HTTPException(409, "chưa có worker nào phục vụ model: thêm worker rồi thử lại")
        if not gateway_up:
            return HTTPException(409, "gateway không trả lời: khởi động lại Kite rồi thử lại")
        loaded = any(row.get("enabled") and row.get("in_gateway")
                     and set(row.get("models") or []) & models for row in rows)
        if not loaded:
            # Chỉ chặn gateway_pending khi có bằng chứng gateway đã trả
            # lời kèm danh sách worker mà worker phục vụ model không nằm
            # trong đó (gateway_state "not_loaded"). Gateway trả lời
            # không có danh sách dùng được ("unknown") thì không khẳng
            # định được — không chặn, nhất quán với /api/chat/info và
            # app._chat_not_ready (U1 Pha 4). Hàng tiêm từ test không có
            # gateway_state thì in_gateway=False là bằng chứng đủ.
            evidence = any(row.get("enabled")
                           and set(row.get("models") or []) & models
                           and row.get("gateway_state", "not_loaded") == "not_loaded"
                           for row in rows)
            if evidence:
                return HTTPException(409, "worker đã tạo nhưng gateway chưa nạp cấu hình: "
                                          "chờ gateway nạp xong (hoặc khởi động lại gateway "
                                          "ở trang Worker) rồi thử lại")
        return None

    # ------------------------------------------------------------------ lead agent
    @router.get("/api/chat/lead-agents")
    async def lead_agents(request: Request):
        """Workers đang hoạt động, theo TÊN WORKER + trạng thái ready.

        Worker tắt (``enabled=false``) KHÔNG có trong danh sách này — bị
        bỏ qua, không hiện mờ/không chọn được. Worker chưa kết nối
        (``ready=false``) vẫn có trong danh sách; FE hiện "— chưa kết nối"
        + disabled, không chọn được.
        ``ready`` = gateway báo ``alive`` (heartbeat ``ready=true`` trong
        90s — ``gateway._alive``) và worker nằm trong gateway, không draining.
        Gateway sập thì ``gateway_up`` là false và mọi worker đều
        ``ready: false`` — không bịa trạng thái.
        """
        auth(request)
        gateway_up, rows = await worker_list()
        agents = []
        for row in rows:
            if not row.get("enabled", True):
                continue
            ready = bool(gateway_up and row.get("alive") and row.get("in_gateway")
                         and not row.get("draining"))
            agents.append({
                "worker_id": row.get("id"), "name": row.get("id"),
                "label": row.get("label") or row.get("id"),
                "type": row.get("type"), "brand": row.get("brand"),
                "models": row.get("models") or [],
                "ready": ready, "alive": bool(row.get("alive")),
                "in_gateway": bool(row.get("in_gateway")),
                "busy": bool(row.get("busy")),
                "loaded_model": row.get("loaded_model"),
                "draining": bool(row.get("draining")),
                "seconds_since_heartbeat": row.get("seconds_since_heartbeat"),
            })
        agents.sort(key=lambda a: (not a["ready"], str(a["worker_id"])))
        return {"gateway_up": gateway_up, "lead_agents": agents,
                "ready_count": sum(1 for a in agents if a["ready"])}

    @router.get("/api/chat/sessions/{kite_session_id}/lead-agent")
    async def get_lead_agent(kite_session_id: str, request: Request):
        auth(request)
        _check_session_id(kite_session_id)
        row = require_session(kite_session_id)
        chosen = _chat_store().get_lead_worker(kite_session_id)
        _, rows = await worker_list()
        live = {str(r.get("id")): r for r in rows}
        worker_id = str(chosen["worker_id"]) if chosen else None
        current = live.get(worker_id) if worker_id else None
        # D4: label không bao giờ None khi worker đã chọn còn tồn tại —
        # label thật của worker, nếu không có thì chính worker_id.
        label = (current.get("label") or worker_id) if current else worker_id
        return {"kite_session_id": kite_session_id,
                "environment_id": row.get("environment_id"),
                "worker_id": worker_id, "worker_name": worker_id,
                "label": label,
                "ready": (bool(current.get("alive") and current.get("in_gateway")
                               and not current.get("draining")) if current else None),
                "note": None if worker_id else "chưa chọn Agent trưởng cho session này"}

    @router.post("/api/chat/sessions/{kite_session_id}/lead-agent")
    async def set_lead_agent(kite_session_id: str, request: Request):
        """Chọn Agent trưởng = 1 worker cho session này (ghi đè lựa chọn cũ).

        Worker tắt (``enabled=false``) không chọn được qua đây (409) — nó
        cũng không có trong danh sách ``GET /api/chat/lead-agents``.

        Đồng bộ khi thiếu (cổng cuối wave 3.5, 30/11): lựa chọn ghi vào
        ``ChatStore.set_lead_worker``, chỉ chấp nhận worker đã đăng ký trong
        bảng ``workers`` của ``scheduler.sqlite3`` — nhưng bảng đó chỉ được
        điền khi chạy tay ``kite provider sync`` (``config.sync_config_to_store``,
        CLI duy nhất gọi nó), còn web/gateway không bao giờ gọi. Worker có thật
        trong config + gateway mà chưa từng sync thì chọn sẽ 404 "is not
        registered" — đó là hồi quy của lane 3 (trước đó lựa chọn ghi file
        lead-agent.json, chỉ kiểm hàng gateway). Nên khi store từ chối vì
        chưa đăng ký, router đồng bộ config -> store rồi thử lại đúng 1 lần;
        đồng bộ là idempotent (giữ quota/heartbeat đã có) nên thử lại an toàn.
        """
        session = auth(request)
        _check_session_id(kite_session_id)
        require_active_session(kite_session_id)
        body = await _body(request)
        worker_id = body.get("worker_id")
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise HTTPException(400, "worker_id phải là chuỗi không rỗng")
        worker_id = worker_id.strip()
        try:
            worker_id.encode("utf-8")
        except UnicodeEncodeError:
            # Lone surrogate: 400 rõ nghĩa thay vì lỗi codec thô khi thông
            # điệp 404 vọng lại worker_id (A6/D9, cùng lớp D4).
            raise HTTPException(400, "worker_id phải là văn bản UTF-8 hợp lệ") from None
        if worker_source is None:
            try:
                ctx.config()
            except Exception as exc:  # noqa: BLE001 - config hỏng là config_error (A6/D13)
                raise HTTPException(
                    409, f"không đọc được cấu hình Kite ({type(exc).__name__}): "
                         "kiểm tra lại cấu hình worker rồi thử lại") from exc
        gateway_up, rows = await worker_list()
        match = next((r for r in rows if str(r.get("id")) == worker_id), None)
        if match is None:
            raise HTTPException(404, f"không có worker {worker_id}")
        if not match.get("enabled", True):
            raise HTTPException(409, f"worker {worker_id} đã tắt")
        directory = session_dir(kite_session_id)
        if not directory.is_dir():
            raise HTTPException(409, "chưa có thư mục chat của session này")
        ready = bool(gateway_up and match.get("alive") and match.get("in_gateway")
                     and not match.get("draining"))
        try:
            _chat_store().set_lead_worker(kite_session_id, worker_id)
        except StoreError as exc:
            if "is not registered" not in str(exc):
                raise _lead_error(exc) from exc
            from ..config import sync_config_to_store
            with scheduler_store() as store:
                sync_config_to_store(ctx.config(), store, now=ctx.clock())
            try:
                _chat_store().set_lead_worker(kite_session_id, worker_id)
            except StoreError as exc2:
                raise _lead_error(exc2) from exc2
        audit(session, "chat_lead_agent", kite_session_id, True,
              {"worker_id": worker_id, "ready": ready})
        return {"kite_session_id": kite_session_id, "worker_id": worker_id,
                "worker_name": worker_id, "label": match.get("label") or worker_id,
                "ready": ready,
                "note": None if ready else "worker chưa ready (chưa heartbeat ready=true trong 90s)"}

    @router.delete("/api/chat/sessions/{kite_session_id}/lead-agent")
    async def clear_lead_agent(kite_session_id: str, request: Request):
        session = auth(request)
        _check_session_id(kite_session_id)
        require_active_session(kite_session_id)
        cleared = _chat_store().clear_lead_worker(kite_session_id)
        audit(session, "chat_lead_agent_clear", kite_session_id)
        return {"kite_session_id": kite_session_id, "worker_id": None, "cleared": cleared}

    # ------------------------------------------------------------------ context (3 tầng)
    @router.get("/api/chat/sessions/{kite_session_id}/context")
    async def session_context(kite_session_id: str, request: Request):
        """Ngữ cảnh session, 3 tầng + tổng token ước tính so với trần 32.000."""
        auth(request)
        _check_session_id(kite_session_id)
        row = require_session(kite_session_id)
        layers: list[dict[str, Any]] = []

        # Tầng 1 — repo: .kite.md ở gốc repo của môi trường (chưa có skill chắt lọc).
        repo_path = env_repo_path(str(row.get("environment_id") or "default"))
        kite_md = ""
        if repo_path:
            try:
                # errors="replace" như chat_store.measure_context: file
                # không phải UTF-8 vẫn đo được tầng repo, không làm hỏng
                # cả panel ngữ cảnh (A6/D1).
                kite_md = (Path(repo_path) / ".kite.md").read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                kite_md = ""
        if len(kite_md) > KITE_MD_MAX_CHARS:
            kite_md = kite_md[:KITE_MD_MAX_CHARS]
        repo_note = None if kite_md else (
            "chưa có dữ liệu thật: repo này chưa có file .kite.md"
            if repo_path else
            "session ở Default, chưa gắn repo nên không có tầng repo")
        layers.append({"tier": 1, "key": "repo", "name": "repo",
                       "label": "Repo (.kite.md)", "source": ".kite.md",
                       "present": bool(kite_md),
                       "repo_path": repo_path,
                       "chars": len(kite_md), "tokens": _estimate_tokens(kite_md),
                       "detail": repo_note, "note": repo_note})

        # Tầng 2 — session: file trong thư mục chat của session.
        directory = session_dir(kite_session_id)
        session_text = ""
        files: list[dict[str, Any]] = []
        if directory.is_dir():
            try:
                entries = sorted(directory.iterdir())
            except OSError:
                # Thư mục mất quyền đọc/biến mất giữa chừng: tầng session
                # trống, không 500 cả panel (A6/D11, cùng lớp D3).
                entries = []
            for path in entries:
                if path.is_file() and not path.name.endswith((".lock", ".tmp")):
                    try:
                        size = path.stat().st_size
                    except OSError:
                        # File vừa bị xóa ở tab khác giữa iterdir và stat:
                        # bỏ qua, không 500 cả panel (A6/D3, cùng guard
                        # V1-9b của list_plans).
                        continue
                    files.append({"name": path.name, "size": size})
            try:
                session_text = (directory / "AGENTS.md").read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                session_text = ""
        if len(session_text) > KITE_MD_MAX_CHARS:
            session_text = session_text[:KITE_MD_MAX_CHARS]
        # D13 (lane chat-c15c17): tầng Session luôn có mô tả — trước đây
        # tầng có dữ liệu thì detail=None nên modal không hiện gì, trong khi
        # tầng Repo/Task trống lại có ghi chú. Mô tả chỉ dùng dữ liệu thật:
        # tiêu đề phiên, môi trường, AGENTS.md của session, file trong thư mục.
        session_title = str(row.get("title") or "Phiên chưa đặt tên")
        session_env = str(row.get("environment_id") or "default")
        file_names = ", ".join(f["name"] for f in files)
        if session_text:
            session_note = (
                f"Phiên “{session_title}” · môi trường {session_env} · "
                f"AGENTS.md của session ({len(session_text)} ký tự)"
                + (f" · {len(files)} file: {file_names}" if files else ""))
        else:
            session_note = (
                f"Phiên “{session_title}” · môi trường {session_env} — "
                "chưa có dữ liệu thật: thư mục session chưa có AGENTS.md")
        layers.append({"tier": 2, "key": "session", "name": "session",
                       "label": "Session", "source": "AGENTS.md",
                       "present": bool(session_text),
                       "chars": len(session_text), "tokens": _estimate_tokens(session_text),
                       "files": files,
                       "detail": session_note, "note": session_note})

        # Tầng 3 — task: task gắn session này (id + trạng thái + mục tiêu, không nạp patch).
        task_text = ""
        tasks: list[dict[str, Any]] = []
        try:
            with scheduler_store() as store:
                all_tasks = store.list_tasks()
        except Exception:  # noqa: BLE001 - store chưa sẵn sàng: tầng task trống, không 500
            all_tasks = []
        for task in all_tasks:
            if str(task.get("chat_session_id") or "") != kite_session_id:
                continue
            goal = ""
            try:
                payload = json.loads(str(task.get("payload_json") or ""))
                if isinstance(payload, dict):
                    goal = str(payload.get("goal") or payload.get("title") or "")
            except ValueError:
                goal = ""
            tasks.append({"task_id": task.get("task_id"), "state": task.get("state"),
                          "task_type": task.get("task_type"), "goal": goal})
            task_text += f"{task.get('task_id')} {task.get('state')} {goal}\n"
        task_note = None if tasks else "chưa có task nào gắn session này"
        layers.append({"tier": 3, "key": "task", "name": "task",
                       "label": "Task", "source": "scheduler store",
                       "present": bool(tasks), "tasks": tasks,
                       "chars": len(task_text), "tokens": _estimate_tokens(task_text),
                       "detail": task_note, "note": task_note})

        total = sum(layer["tokens"] for layer in layers)
        # Shape chuẩn (wave 2): ``tiers`` + ``total_tokens`` — FE đọc đúng
        # hai trường này. ``layers`` + ``total_tokens_estimate`` giữ lại
        # làm alias tương thích, cùng một list / cùng một số.
        return {"kite_session_id": kite_session_id, "tiers": layers,
                "total_tokens": total, "token_cap": CONTEXT_TOKEN_CAP,
                "over_cap": total > CONTEXT_TOKEN_CAP,
                "token_note": "ước tính bằng ceil(ký tự / 4), không phải đếm tokenizer thật",
                "layers": layers, "total_tokens_estimate": total,
                "distillation": {
                    "available": False,
                    "note": "skill chắt lọc ngữ cảnh (lọc phần liên quan, tóm tắt, cắt phần ít "
                            "liên quan nhất khi vượt trần) là thiết kế đã duyệt ngày 29/11, "
                            "chưa có trong code thật — endpoint hiện chỉ đọc .kite.md nguyên "
                            "văn và ước tính token, chưa tóm tắt hay lọc gì."}}

    # ------------------------------------------------------------------ OpenCode, theo session Kite
    def _check_opencode_allowed(method: str, path: str, body: dict | None) -> None:
        """The (method, path) must be in app.py's OPENCODE_ROUTES allowlist."""
        from .app import OPENCODE_ROUTES

        for methods, pattern, allowed in OPENCODE_ROUTES:
            if method in methods and pattern.fullmatch(path):
                extra = set(body or {}) - set(allowed or frozenset())
                if extra:
                    raise HTTPException(400, f"OpenCode: không gửi được {', '.join(sorted(extra))} từ web")
                return
        raise HTTPException(403, "web không mở đường này của OpenCode")

    def _parse_session_id(data: Any) -> str | None:
        if isinstance(data, dict):
            if isinstance(data.get("id"), str) and data["id"]:
                return data["id"]
            if isinstance(data.get("sessionID"), str) and data["sessionID"]:
                return data["sessionID"]
            return _parse_session_id(data.get("data"))
        return None

    async def _opencode_sessions_in_dir(directory: Path) -> list[dict[str, Any]]:
        """OpenCode sessions inside one Kite session's folder (502 when unreachable)."""
        if not (directory / "opencode.json").is_file():
            # Thư mục của chính session này (không phải thư mục legacy):
            # mất file nghĩa là thư mục session đã mất/hỏng — chat setup
            # không dựng lại được nó, tạo session mới mới đúng.
            raise HTTPException(409, "thư mục chat của session này đã mất: tạo session mới")
        status, data = await _opencode("GET", "api/session",
                                       params={"directory": str(directory), "limit": "100"})
        if status != 200:
            raise HTTPException(502, f"không liệt kê được session OpenCode (HTTP {status})")
        items = data.get("data") if isinstance(data, dict) else data
        return [item for item in (items or []) if isinstance(item, dict)]

    def _pick_latest(items: list[dict[str, Any]]) -> str | None:
        """Newest OpenCode session in the folder (by time.created, else list order)."""
        best: dict[str, Any] | None = None
        best_time = -1.0
        for item in items:
            if not _parse_session_id(item):
                # Mục không có id dùng được không được che các session thật
                # (nó thắng vòng so thời gian rồi trả None → tạo session
                # mới thừa thay vì dùng session mới nhất có thật, A6/D7).
                continue
            created = ((item.get("time") or {}).get("created")
                       if isinstance(item.get("time"), dict) else None)
            try:
                stamp = float(created) if isinstance(created, (int, float)) else 0.0
            except (OverflowError, ValueError):
                # OpenCode trả time.created là số nguyên khổng lồ
                # (10**400): float() tràn → coi như không có dấu thời
                # gian, không 500 cả prompt/stop (A6/D7).
                stamp = 0.0
            if stamp != stamp:  # NaN từ JSON thượng nguồn: so sánh luôn sai
                stamp = 0.0
            if best is None or stamp >= best_time:
                best, best_time = item, stamp
        return _parse_session_id(best) if best is not None else None

    async def _resolve_opencode_session(directory: Path, wanted: str | None,
                                        *, create: bool, agent: str | None = None) -> str:
        """The OpenCode session to talk to: the named one (must be in this folder),
        the newest in the folder, or a fresh one when ``create``."""
        items = await _opencode_sessions_in_dir(directory)
        known = {sid for item in items if (sid := _parse_session_id(item))}
        if wanted:
            if wanted not in known:
                raise HTTPException(404, "session OpenCode không thuộc session chat này")
            return wanted
        latest = _pick_latest(items)
        if latest is not None:
            return latest
        if not create:
            raise HTTPException(404, "session chat này chưa có session OpenCode nào")
        body: dict[str, Any] = {"location": {"directory": str(directory)}}
        if agent:
            body["agent"] = agent
        # The allowlist check sees only what the browser may send (agent):
        # location is set by Kite itself, like app.py's opencode route does.
        _check_opencode_allowed("POST", "api/session", {"agent": agent} if agent else {})
        status, data = await _opencode("POST", "api/session", json_body=body)
        if status not in (200, 201):
            raise HTTPException(502, f"không tạo được session OpenCode (HTTP {status})")
        created = _parse_session_id(data)
        if not created:
            raise HTTPException(502, "OpenCode không trả id session")
        return created

    async def _post_prompt(opencode_session_id: str, text: str) -> dict[str, Any]:
        """POST a prompt; waits at most 5s for the reply (UI polls history after)."""
        if opencode_call is not None:
            status, _data = await _opencode(
                "POST", f"api/session/{opencode_session_id}/prompt", json_body={"text": text})
            return {"accepted": status in (200, 201),
                    "note": "đã gửi prompt" if status in (200, 201)
                            else f"OpenCode trả HTTP {status}"}
        import aiohttp

        url, password = await asyncio.to_thread(ctx.opencode)
        headers = _opencode_headers(password)
        headers["Content-Type"] = "application/json"
        factory = getattr(ctx, "http_factory", None) or aiohttp.ClientSession
        client = factory()
        try:
            async with client.request(
                    "POST", f"{url}/api/session/{opencode_session_id}/prompt",
                    data=json.dumps({"text": text}, ensure_ascii=False).encode(), headers=headers,
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)) as response:
                if response.status not in (200, 201):
                    return {"accepted": False, "note": f"OpenCode trả HTTP {response.status}"}
                try:
                    await asyncio.wait_for(response.read(), timeout=PROMPT_REPLY_TIMEOUT)
                    return {"accepted": True, "note": "đã gửi prompt, agent đã trả lời"}
                except asyncio.TimeoutError:
                    return {"accepted": True, "note": "đã gửi prompt, không chờ agent trả lời"}
        except Exception as exc:
            return {"accepted": False, "note": f"{type(exc).__name__}: {exc}"}
        finally:
            await client.close()

    @router.get("/api/chat/sessions/{kite_session_id}/messages")
    async def session_messages(kite_session_id: str, request: Request):
        """Lịch sử chat của session Kite: tin nhắn của mọi session OpenCode trong thư mục nó."""
        auth(request)
        _check_session_id(kite_session_id)
        require_session(kite_session_id)
        items = await _opencode_sessions_in_dir(session_dir(kite_session_id))
        sessions: list[dict[str, Any]] = []
        total = 0
        for item in items:
            opencode_id = _parse_session_id(item)
            if not opencode_id:
                continue
            _check_opencode_allowed("GET", f"api/session/{opencode_id}/message", None)
            status, data = await _opencode("GET", f"api/session/{opencode_id}/message")
            if status != 200:
                raise HTTPException(502, f"không đọc được lịch sử (HTTP {status})")
            messages = data.get("data") if isinstance(data, dict) else data
            messages = messages if isinstance(messages, list) else []
            total += len(messages)
            sessions.append({"opencode_session_id": opencode_id, "messages": messages})
        return {"kite_session_id": kite_session_id, "sessions": sessions,
                "message_count": total,
                "note": None if sessions else "chưa có dữ liệu thật: chưa có session OpenCode nào"}

    @router.post("/api/chat/sessions/{kite_session_id}/prompt")
    async def session_prompt(kite_session_id: str, request: Request):
        """Gửi tin nhắn vào session chat (tạo session OpenCode mới nếu chưa có)."""
        session = auth(request)
        _check_session_id(kite_session_id)
        require_active_session(kite_session_id)
        body = await _body(request)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HTTPException(400, "text phải là chuỗi không rỗng")
        wanted = body.get("opencode_session_id")
        if wanted is not None and not isinstance(wanted, str):
            raise HTTPException(400, "opencode_session_id phải là chuỗi")
        agent = body.get("agent")
        if agent is not None and not isinstance(agent, str):
            raise HTTPException(400, "agent phải là chuỗi")
        for value, field in ((text, "text"), (wanted, "opencode_session_id"),
                             (agent, "agent")):
            if value is None:
                continue
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                # Lone surrogate: 400 rõ nghĩa thay vì lỗi codec lúc gọi
                # OpenCode (A6/D4).
                raise HTTPException(400, f"{field} phải là văn bản UTF-8 hợp lệ") from None
        blocked = await _chat_blocked()
        if blocked is not None:
            raise blocked
        _check_opencode_allowed("POST", "api/session", {"agent": agent} if agent else {})
        opencode_id = await _resolve_opencode_session(
            session_dir(kite_session_id), wanted, create=True, agent=agent)
        # Record the mapping like the F1 proxy path does: without it the Kite
        # row keeps opencode_session_id NULL, the Chat tab's ensure creates a
        # second (empty) OpenCode session, and the conversation this prompt
        # just wrote becomes invisible in the UI. Best effort — a mapping
        # failure never breaks the prompt itself.
        try:
            with scheduler_store() as store:
                store.set_chat_session_opencode_id(kite_session_id, opencode_id)
        except Exception:  # noqa: BLE001 - mapping is best effort
            pass
        _check_opencode_allowed("POST", f"api/session/{opencode_id}/prompt", {"text": text})
        result = await _post_prompt(opencode_id, text)
        if not result["accepted"]:
            raise HTTPException(502, f"không gửi được prompt: {result['note']}")
        audit(session, "chat_message", kite_session_id, True,
              {"opencode_session_id": opencode_id})
        return {"kite_session_id": kite_session_id, "opencode_session_id": opencode_id,
                "accepted": True, "note": result["note"]}

    @router.post("/api/chat/sessions/{kite_session_id}/stop")
    async def session_stop(kite_session_id: str, request: Request):
        """Dừng agent đang chạy trong session chat (OpenCode interrupt)."""
        session = auth(request)
        _check_session_id(kite_session_id)
        require_active_session(kite_session_id)
        body = await _body(request) if await request.body() else {}
        wanted = body.get("opencode_session_id")
        if wanted is not None and not isinstance(wanted, str):
            raise HTTPException(400, "opencode_session_id phải là chuỗi")
        opencode_id = await _resolve_opencode_session(
            session_dir(kite_session_id), wanted, create=False)
        _check_opencode_allowed("POST", f"api/session/{opencode_id}/interrupt", {})
        status, _data = await _opencode("POST", f"api/session/{opencode_id}/interrupt",
                                        json_body={})
        if status not in (200, 201, 204):
            raise HTTPException(502, f"không dừng được agent (HTTP {status})")
        audit(session, "chat_stop", kite_session_id, True, {"opencode_session_id": opencode_id})
        return {"kite_session_id": kite_session_id, "opencode_session_id": opencode_id,
                "stopped": True}

    # ------------------------------------------------------------------ kế hoạch .md
    def _check_plan_name(name: str) -> str:
        if not isinstance(name, str) or not _PLAN_NAME.fullmatch(name) or ".." in name:
            raise HTTPException(400, "tên kế hoạch phải dạng <tên>.md, chỉ chữ/số/./_/-")
        return name

    def _plan_path(name: str) -> Path:
        return plans_dir() / _check_plan_name(name)

    def _write_plan(path: Path, content: str) -> None:
        """Atomic write (.tmp + os.replace), như secretary.save_report.

        Tên file tạm duy nhất theo lần ghi: hai tab ghi cùng một kế hoạch
        không giẫm lên cùng một .tmp (trước đây temp dùng chung tên nên
        os.replace của lần thua ném FileNotFoundError -> 500, V1-9b)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
        try:
            temp.write_text(content, encoding="utf-8")
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def _create_plan_file(path: Path, content: str) -> bool:
        """Tạo file kế hoạch độc quyền: True khi lần gọi này thắng tên,
        False khi tên đã có (kể cả thua đua). Ghi temp duy nhất rồi
        os.link — link thất bại nguyên tử nếu đích đã tồn tại, nên hai
        POST cùng tên đồng thời không thể cùng qua vòng kiểm exists."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
        try:
            temp.write_text(content, encoding="utf-8")
            try:
                os.link(temp, path)
            except FileExistsError:
                return False
            return True
        finally:
            temp.unlink(missing_ok=True)

    def _plan_schedules(plan_path: Path) -> list[str]:
        try:
            return [s.id for s in _schedules().list()
                    if str(s.plan_path) == str(plan_path)]
        except Exception:  # noqa: BLE001 - store lỗi: lịch trống, không 500 cả trang
            return []

    def _plan_out(path: Path) -> dict[str, Any]:
        stat = path.stat()
        # Đếm ký tự trên bản decode replace: một file plan hỏng UTF-8
        # không được làm hỏng cả danh sách kế hoạch (A6/D1); đọc nội dung
        # nguyên văn vẫn chặt ở get_plan.
        chars = len(path.read_bytes().decode("utf-8", "replace"))
        return {"name": path.name, "path": str(path),
                "chars": chars,
                "updated_at": stat.st_mtime, "schedules": _plan_schedules(path)}

    @router.get("/api/chat/plans")
    async def list_plans(request: Request):
        auth(request)
        folder = plans_dir()
        if not folder.is_dir():
            return {"plans": []}
        plans = []
        for p in sorted(folder.glob("*.md")):
            try:
                plans.append(_plan_out(p))
            except OSError:
                # File vừa bị xóa ở tab khác giữa glob và đọc: bỏ qua,
                # không 500 cả danh sách (V1-9b).
                continue
        return {"plans": plans}

    def _check_plan_content(content: Any) -> str:
        if not isinstance(content, str):
            raise HTTPException(400, "content phải là chuỗi")
        if len(content) > PLAN_MAX_CHARS:
            raise HTTPException(400, f"content tối đa {PLAN_MAX_CHARS} ký tự")
        try:
            content.encode("utf-8")
        except UnicodeEncodeError:
            # Lone surrogate từ JSON "\ud800": 400 rõ nghĩa thay vì lỗi
            # codec thô lúc ghi file (A6/D4).
            raise HTTPException(400, "content phải là văn bản UTF-8 hợp lệ") from None
        return content

    @router.post("/api/chat/plans")
    async def create_plan(request: Request):
        """Tạo kế hoạch .md; kèm ``schedule`` thì đặt lịch chạy lặp theo thứ + giờ."""
        session = auth(request)
        body = await _body(request)
        name = _check_plan_name(body.get("name") or "")
        content = _check_plan_content(body.get("content"))
        path = _plan_path(name)
        if path.exists():
            raise HTTPException(409, f"đã có kế hoạch {name}")
        schedule = body.get("schedule")
        weekdays: list[int] | None = None
        run_at: str | None = None
        if schedule is not None:
            if not isinstance(schedule, dict):
                raise HTTPException(400, "schedule phải là object")
            weekdays = schedule.get("weekdays") or []
            run_at = schedule.get("run_at")
            if not isinstance(run_at, str):
                raise HTTPException(400, "schedule.run_at phải là chuỗi HH:MM")
            if (not isinstance(weekdays, list)
                    or any(type(d) is not int for d in weekdays)):
                raise HTTPException(400, "schedule.weekdays phải là danh sách số 1 (Thứ 2) .. 7 (CN)")
        # Giành tên nguyên tử (V1-9b): vòng exists() ở trên chỉ là đường
        # tắt; hai POST cùng tên đồng thời chỉ một lần link thắng, lần
        # thua 409 thay vì ghi đè + tạo lịch trùng.
        try:
            created = _create_plan_file(path, content)
        except OSError as exc:
            # Thư mục chat-plans bị chặn (file thường/mất quyền ghi):
            # 409 đúng trạng thái máy chủ, không 500 trần (A6/D2).
            raise HTTPException(409, f"không ghi được file kế hoạch: {exc}") from exc
        if not created:
            raise HTTPException(409, f"đã có kế hoạch {name}")
        schedule_out: dict[str, Any] | None = None
        if schedule is not None:
            assert weekdays is not None and run_at is not None
            try:
                created = _schedules().create(plan_path=str(path), kind="weekly",
                                              run_at=run_at, weekdays=tuple(weekdays))
            except ValueError as exc:
                path.unlink(missing_ok=True)
                raise HTTPException(400, str(exc)) from exc
            except StoreError as exc:
                # Kho lịch lỗi: gỡ file vừa tạo (không để kế hoạch mồ côi
                # không lịch) và trả 409 thay vì 500 trần (A6/D2).
                path.unlink(missing_ok=True)
                raise HTTPException(409, f"không tạo được lịch cho kế hoạch: {exc}") from exc
            schedule_out = created.to_dict()
        audit(session, "chat_plan_create", name, True,
              {"schedule": schedule_out["id"] if schedule_out else None})
        try:
            out = _plan_out(path)
        except OSError as exc:
            # File vừa biến mất giữa ghi và đọc tóm tắt (tab khác xóa):
            # 409 rõ nghĩa, không 500 trần (A6/D15).
            raise HTTPException(409, f"không đọc lại được kế hoạch {name}: {exc}") from exc
        out["schedule"] = schedule_out
        return JSONResponse(status_code=201, content=out)

    @router.get("/api/chat/plans/{name}")
    async def get_plan(name: str, request: Request):
        auth(request)
        path = _plan_path(name)
        if not path.is_file():
            raise HTTPException(404, f"không có kế hoạch {name}")
        try:
            out = _plan_out(path)
            out["content"] = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # Vừa bị xóa ở tab khác: 404 đúng nghĩa, không 500 (V1-9b).
            raise HTTPException(404, f"không có kế hoạch {name}") from None
        except UnicodeDecodeError:
            # File trên đĩa không phải UTF-8 (sửa tay/hỏng): 409 rõ nghĩa,
            # không lỗi codec thô và không 500 (A6/D1).
            raise HTTPException(
                409, f"file kế hoạch {name} không phải UTF-8: sửa file trên đĩa rồi thử lại"
            ) from None
        except OSError as exc:
            raise HTTPException(409, f"không đọc được kế hoạch {name}: {exc}") from exc
        return out

    @router.patch("/api/chat/plans/{name}")
    async def update_plan(name: str, request: Request):
        session = auth(request)
        body = await _body(request)
        unknown = set(body) - {"content"}
        if unknown:
            raise HTTPException(400, f"không sửa được trường: {', '.join(sorted(unknown))}")
        content = _check_plan_content(body.get("content"))
        path = _plan_path(name)
        if not path.is_file():
            raise HTTPException(404, f"không có kế hoạch {name}")
        try:
            _write_plan(path, content)
        except OSError as exc:
            raise HTTPException(409, f"không ghi được file kế hoạch: {exc}") from exc
        audit(session, "chat_plan_update", name)
        try:
            out = _plan_out(path)
        except OSError as exc:
            raise HTTPException(409, f"không đọc lại được kế hoạch {name}: {exc}") from exc
        out["content"] = content
        return out

    @router.delete("/api/chat/plans/{name}")
    async def delete_plan(name: str, request: Request):
        session = auth(request)
        path = _plan_path(name)
        if not path.is_file():
            raise HTTPException(404, f"không có kế hoạch {name}")
        removed = 0
        try:
            # Liệt kê chặt khi xóa: _plan_schedules (bản hiển thị) nuốt lỗi
            # kho thành [] — dùng nó ở đây sẽ xóa file và để lại lịch mồ
            # côi trỏ vào plan không còn khi kho lỗi (A6/D15).
            schedule_ids = [s.id for s in _schedules().list()
                            if str(s.plan_path) == str(path)]
            for schedule_id in schedule_ids:
                if _schedules().delete(schedule_id):
                    removed += 1
        except StoreError as exc:
            # Kho lịch lỗi giữa chừng: giữ file kế hoạch (thử lại xóa được
            # phần lịch còn lại), trả 409 thay vì 500 trần (A6/D8).
            raise HTTPException(
                409, f"không xóa được lịch của kế hoạch {name}: {exc}") from exc
        try:
            path.unlink()
        except OSError as exc:
            raise HTTPException(409, f"không xóa được file kế hoạch: {exc}") from exc
        audit(session, "chat_plan_delete", name, True, {"schedules_deleted": removed})
        return {"deleted": True, "name": name, "schedules_deleted": removed}

    # ------------------------------------------------------------------ D2 (chỉ đọc)
    @router.get("/api/chat/d2/{task_id}")
    async def d2_status(task_id: str, request: Request):
        """Trạng thái mã xác nhận 1 lần cho apply/commit của một task.

        Không cấp mã ở đây: mã lấy bằng ``POST /api/tasks/{id}/confirm-codes``
        (sau mật khẩu + 2FA mới) hoặc ``kite tasks confirm`` trên máy. Endpoint
        này chỉ cho trang Chat biết có hiện ô nhập mã không.
        """
        auth(request)
        from .. import confirm
        from ..backend import task_slug

        try:
            ops = ctx.ops()
        except Exception:  # noqa: BLE001 - config hỏng: d2 vẫn đọc được trạng thái patch (A6/D13)
            ops = None
        resolve = getattr(ops, "resolve", None)
        if callable(resolve):
            try:
                resolved = resolve(task_id)
            except Exception as exc:  # noqa: BLE001 - ops không biết task này
                raise HTTPException(404, f"không có task {task_id}") from exc
        else:
            resolved = task_id
        patch_path = state_dir / "tasks" / task_slug(str(resolved)) / "result.patch"
        patch_sha = None
        try:
            if patch_path.is_file() and patch_path.stat().st_size > 0:
                patch_sha = confirm.patch_sha256(patch_path.read_bytes())
        except OSError:
            # Patch vừa bị xóa/đổi ở tab khác giữa is_file và read: coi
            # như chưa có patch, không 500 (A6/D12, cùng lớp D3).
            patch_sha = None
        try:
            web_codes = bool(ctx.config().web_confirm_codes)
        except Exception:  # noqa: BLE001 - config chưa đọc được: coi như chưa bật
            web_codes = False
        return {"task_id": str(resolved), "patch_present": patch_sha is not None,
                "patch_sha256": patch_sha, "patch_path": str(patch_path),
                "web_confirm_codes": web_codes,
                "code_ttl_minutes": confirm.CODE_TTL_SECONDS // 60,
                "code_note": "mã token_urlsafe(18), dùng 1 lần trong 15 phút, gắn hash patch",
                "apply_endpoint": f"/api/tasks/{resolved}/apply",
                "commit_endpoint": f"/api/tasks/{resolved}/commit",
                "issue_codes_endpoint": f"/api/tasks/{resolved}/confirm-codes",
                "note": None if patch_sha else "chưa có dữ liệu thật: task chưa có patch kết quả"}

    # ------------------------------------------------------------------ báo cáo thư ký (alias mỏng)
    @router.get("/api/chat/secretary/reports")
    async def chat_secretary_reports(request: Request):
        auth(request)
        return {"reports": list_secretary_reports(state_dir)}

    @router.get("/api/chat/secretary/reports/{date}")
    async def chat_secretary_report(request: Request, date: str):
        auth(request)
        if sec.parse_report_date(date) is None:
            raise HTTPException(400, "ngày phải dạng YYYY-MM-DD")
        markdown = load_secretary_report(state_dir, date)
        if markdown is None:
            raise HTTPException(404, f"không có báo cáo ngày {date}")
        return {"date": date, "markdown": markdown}

    return router


# ---------------------------------------------------------------------- OpenCode helpers
def _opencode_headers(password: str | None) -> dict[str, str]:
    """Basic ``opencode:<password>`` auth, mirroring ``app.py``."""
    if not password:
        return {}
    return {"Authorization": "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()}


async def _call_opencode(ctx: Any, method: str, path: str, *, json_body: dict | None = None,
                         params: dict | None = None):
    """One OpenCode call through ``ctx``'s http factory (mirrors secretary_api)."""
    import aiohttp

    url, password = await asyncio.to_thread(ctx.opencode)
    headers = _opencode_headers(password)
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    factory = getattr(ctx, "http_factory", None) or aiohttp.ClientSession
    client = factory()
    try:
        async with client.request(method, f"{url}/{path}", params=params or {},
                                  data=json.dumps(json_body, ensure_ascii=False).encode()
                                  if json_body is not None else None,
                                  headers=headers,
                                  timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)) as response:
            raw = await response.read()
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else None
            except (ValueError, UnicodeDecodeError):
                parsed = raw.decode("utf-8", "replace") if raw else None
            return response.status, parsed
    except Exception as exc:
        raise HTTPException(502, f"không gọi được OpenCode ({type(exc).__name__}); "
                                 "kiểm tra dịch vụ kite-opencode") from exc
    finally:
        await client.close()


__all__ = ["CONTEXT_TOKEN_CAP", "create_router"]
