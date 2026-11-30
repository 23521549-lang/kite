"""Connect API — trang Connect, đợt rebuild UI (router riêng, mở rộng Gói 5).

TÁI DÙNG, không bịa endpoint: mọi route Gói 5 đã có (list/thêm/quét/test/bật/tắt/
xóa MCP + skill, inventory, platforms catalogue) vẫn nằm trong
``poc/kaggle_worker/web/connect.py`` (``build_router``, đã mount ở ``app.py``
dòng ~2116) và KHÔNG được đăng ký lại ở đây — router này chỉ thêm những route
còn thiếu cho trang Connect:

* ``PUT /api/connect/mcp/{id}`` và ``PUT /api/connect/skills/{id}`` — sửa.
  Đổi tên thì giữ nguyên lần quét; đổi bất cứ thứ gì quyết định mã chạy
  (lệnh chạy, đường dẫn mã nguồn, địa chỉ, package/version, lệnh server,
  scanner) thì vô hiệu lần quét (``last_scan=None``, ``enabled=False``) và
  cổng Bật (``engine.can_enable`` + ``scan_fingerprint``) bắt quét lại.
* ``POST /api/connect/skills/upload`` — nhận file ``.md``/``.zip``, trích tên/
  mô tả/phiên bản từ nội dung (frontmatter YAML hoặc tiêu đề H1/đoạn đầu),
  lưu vào ``<state_dir>/connect/skills/<id>/`` rồi QUÉT NGAY bằng bộ quét
  skill đã đánh giá (skillshield 1.3.0 + Argus 0.2.1, cặp bắt buộc) và trả
  cả tool lẫn báo cáo quét.
* Công cụ (API platforms) tự thêm: ``POST /api/connect/platforms``,
  ``GET /api/connect/platforms/custom``, ``GET/PUT/DELETE
  /api/connect/platforms/{id}``, ``POST .../enable|disable`` (cờ bật/tắt;
  platform là địa chỉ API, không phải mã chạy, nên không qua cổng quét mã),
  ``POST /api/connect/platforms/{id}/test`` — "Thử kết nối": GET tới địa chỉ
  API, chỉ kiểm tới được máy chủ không (mọi mã HTTP trả về đều tính là tới
  được; lỗi mạng/TLS/timeout mới là không tới được). KHÔNG gửi secret/token
  theo request kiểm tra. Với 4 platform catalogue (github/ntfy/drive/docs)
  thì test dùng địa chỉ kiểm tra công khai của từng hãng; ntfy dùng root của
  server đã cấu hình (resolve từ ``file:``/``env:`` qua ``resolve_secret``),
  không bao giờ GET chính topic URL. ``POST /platforms`` nhận thêm field
  ``api_key`` (tùy chọn): key được niêm phong ngay vào file riêng 0600
  ``secrets/connect_platform_<id>`` qua ``ConnectStore.set_platform_api_key``
  (Sealer AES-256-GCM, như token MCP remote) — store chỉ giữ ``api_key_ref``
  + ``has_api_key``, key KHÔNG vào DB, KHÔNG vào ``tools.json``, KHÔNG trả về
  trong bất kỳ response nào.

NGUỒN SỰ THẬT — CONNECT STORE (nối ở đợt tích hợp WAVE 2, theo quyết định
của parent): router này KHÔNG đọc/ghi ``tools.json`` trực tiếp. Mọi thao tác
đi qua :class:`poc.kaggle_worker.web.connect_store.ConnectStore`
(``<state_dir>/connect/connect.sqlite3``): đầu mỗi request, store nhận
(``sync_from_registry``) các mục router Gói 5 (``web/connect.py``) đã ghi vào
``tools.json``; ghi xong, store ghi gương trở lại ``tools.json``
(``sync_to_registry``) để inventory cũ, cổng Bật (``engine.can_enable``) và
chỗ merge MCP vào chat vẫn đọc được cùng một trạng thái. Các field registry
mà schema v1 của store không mô hình (package ``lock``, ``scan_fingerprint``,
``has_auth``, platform ``enabled``/``last_check``) được gương giữ nguyên, nên
ghi qua store không làm mất dữ liệu cũ. ``tools.json`` vì thế chỉ còn là bản
gương đọc-tương-thích; router Gói 5 vẫn đọc nó (inventory), các route ghi cũ
của nó vẫn ghi thẳng ``tools.json`` (store nhận lại ở request sau) — riêng
route xóa cũ cũng xóa luôn row trong store, để gương không hồi sinh mục đã
xóa. Chuyển hẳn các route ghi cũ sang store là đề xuất riêng, chưa làm ở đây.

MOUNT (wave tích hợp gắn vào ``app.py``, TRƯỚC route catch-all ``/{path:path}``,
cạnh chỗ mount ``web/connect.py`` — không sửa ``app.py`` trong lane này)::

    from .connect_api import build_connect_api_router
    app.include_router(build_connect_api_router(ctx, auth))

Prefix: ``/api/connect`` (chung với router Gói 5; các path ở đây không trùng
path nào của router đó, nên mount cả hai không sinh route trùng).

5 GIỚI HẠN CỦA MCP PACKAGE (đã implement trong ``poc/kaggle_worker/connect.py``,
router này chỉ nối tiếp, không nới): (1) không bao giờ chạy package trên host —
download chỉ là HTTPS GET lấy bytes + kiểm hash, mọi install/list chạy trong
container quét dùng một lần (``--rm``, ``network=none``, ``--ignore-scripts``);
(2) chỉ registry chính thức (registry.npmjs.org / pypi.org), version ghim tuyệt
đối, integrity sha512 ghi lock và kiểm lại mỗi lần dùng (enable, scan);
(3) version publish chưa đủ 7 ngày thì quét ra ``wait``, không bao giờ ``pass``;
(4) quét toàn bộ cây phụ thuộc qua OSV.dev ``querybatch`` — một dep xấu là cả
package rớt; (5) lúc chạy thật, MCP package vẫn chạy native trên EC2 với quyền
owner — câu ``runtime_warning`` đi kèm mọi answer để UI hiện rõ, và Bật là chủ
chấp nhận rủi ro còn lại đó. Sửa version của package ở đây cũng chạy lại
``validate_package_spec`` (giới hạn 2) rồi vô hiệu lần quét cũ (giới hạn 2/3/4
được kiểm lại ở lần quét sau).

QUÉT BẢO MẬT: MCP có mã nguồn quét bằng MCPiranha 0.4.1 (binary ngoài, thiếu
binary thì quét fail-closed, không bao giờ tự cho qua); skill quét bằng cặp
skillshield+argus (đánh giá offline 4 ứng viên, xem
``~/workspace/kite-ui-build/goi-5-research/BAO-CAO-DANH-GIA.md``); Snyk CHỈ
là dự phòng, KHÔNG nối vào code (không token, không dependency) — nếu một
ngày cần thì đó là đề xuất riêng, không tự thêm lặng lẽ. Kết quả quét lưu kèm
mục (``last_scan``: ngày quét + scanner + phiên bản đã quét + fingerprint mã
đã quét); cổng Bật chỉ mở khi quét gần nhất ``pass`` VÀ mã chưa đổi.

CHƯA KIỂM TRÊN SCANNER THẬT: máy này (VM) không có binary ``mcpiranha``,
``skillshield``, ``argus`` và không có Docker, nên mọi lần quét chạy ở đây đều
fail-closed với finding ``scanner-missing`` — đó là hành vi đúng (khóa lại),
không phải "đã quét sạch". Kiểm chứng live trên scanner thật là việc của
CI/EC2, xem báo cáo cuối lane.
"""

from __future__ import annotations

import asyncio
import io
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from .. import connect as engine
from ..config import resolve_secret
from .connect import PLATFORM_CATALOGUE, _platform_status
from .connect_store import ConnectStore, ConnectStoreError, _SECRET_CONFIG_KEYS
from .workers import write_secret

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_ZIP_FILES = 200
MAX_ZIP_FILE_BYTES = 5 * 1024 * 1024
MAX_SKILL_DIR_BYTES = 10 * 1024 * 1024
PROBE_TIMEOUT_SECONDS = 10

# Địa chỉ kiểm tra công khai cho platform catalogue: chỉ để biết máy chủ có
# trả lời không (reachability), không kiểm credential của chủ.
PLATFORM_CHECK_URLS = {
    "github": "https://api.github.com",
    "drive": "https://www.googleapis.com",
    "docs": "https://www.googleapis.com",
}
_CATALOGUE_IDS = {entry["id"] for entry in PLATFORM_CATALOGUE}


class McpUpdateIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    config: dict | None = None
    auth_secret: str | None = Field(default=None, max_length=1000)


class SkillUpdateIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    path: str | None = Field(default=None, max_length=500)
    scanner: str | None = Field(default=None, max_length=80)


class PlatformCreateIn(BaseModel):
    name: str = Field(max_length=80)
    api_url: str = Field(max_length=500)
    api_key: str | None = Field(default=None, max_length=1000)


class PlatformUpdateIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    api_url: str | None = Field(default=None, max_length=500)


def build_connect_api_router(ctx, auth) -> APIRouter:
    """Routes mở rộng cho trang Connect; ``auth`` là session/CSRF check của create_app.

    Nguồn sự thật là :class:`ConnectStore` (xem docstring module): router này
    không gọi ``engine.load_registry`` / ``engine.save_registry`` trực tiếp —
    mọi đọc/ghi đi qua store, gương ``tools.json`` do store giữ.
    """
    router = APIRouter(prefix="/api/connect")
    store = ConnectStore(ctx.state_dir, sealer=getattr(ctx, "sealer", None))

    def audit(session, action: str, target: str, detail: dict | None = None) -> None:
        ctx.store.audit(session.user.username, session.ip, action, target, True, detail or {})

    def adopt() -> None:
        """Nhận các mục router Gói 5 đã ghi vào ``tools.json`` vào store
        (một chiều, idempotent)."""
        store.sync_from_registry()

    def merged() -> dict:
        """Registry đã gộp store — hình mà ``public_tool`` và cổng Bật đọc."""
        return store.merged_registry(catalogue_ids=_CATALOGUE_IDS)

    def sync(*, overrides: dict | None = None) -> dict:
        """Ghi gương store -> ``tools.json`` (xem ``ConnectStore.sync_to_registry``)."""
        return store.sync_to_registry(catalogue_ids=_CATALOGUE_IDS, overrides=overrides)

    def get_tool(collection: str, tool_id: str) -> dict:
        tool = engine.find_tool(merged(), collection, tool_id)
        if tool is None:
            raise HTTPException(404, f"không có tool {tool_id}")
        return tool

    def _validate_mcp_config(kind: str, config: dict) -> None:
        """Cùng luật với route thêm MCP (web/connect.py): local/source cần
        command, package cần spec ghim + registry chính thức, remote cần https."""
        if kind in ("local", "source"):
            command = config.get("command")
            if not command or not all(isinstance(p, str) and p for p in command):
                raise HTTPException(400, "MCP local cần config.command là danh sách lệnh")
        elif kind == "package":
            ecosystem = config.get("ecosystem", "npm")
            registry = config.get("registry") or (
                engine.OFFICIAL_NPM_REGISTRY if ecosystem == "npm"
                else engine.OFFICIAL_PYPI_REGISTRY)
            config["registry"] = registry
            try:
                engine.validate_package_spec(ecosystem, config.get("package", ""),
                                             config.get("version", ""), registry)
            except engine.ConnectError as exc:
                raise HTTPException(400, str(exc)) from exc
        elif kind == "remote":
            url = config.get("url", "")
            if not isinstance(url, str) or not url.startswith("https://"):
                raise HTTPException(400, "remote MCP phải dùng https://")
        else:
            raise HTTPException(400, f"kind MCP không hỗ trợ: {kind!r}")

    # ------------------------------------------------------------------ get một mục
    @router.get("/mcp/{tool_id}")
    async def get_mcp(tool_id: str, request: Request):
        auth(request)
        adopt()
        return engine.public_tool(get_tool("mcp", tool_id))

    @router.get("/skills/{tool_id}")
    async def get_skill(tool_id: str, request: Request):
        auth(request)
        adopt()
        return engine.public_tool(get_tool("skills", tool_id))

    # ------------------------------------------------------------------ sửa MCP / skill
    @router.put("/mcp/{tool_id}")
    async def update_mcp(tool_id: str, body: McpUpdateIn, request: Request):
        session = auth(request)
        adopt()
        row = store.get_mcp(tool_id)
        if row is None:
            raise HTTPException(404, f"không có tool {tool_id}")
        before = engine.config_fingerprint(get_tool("mcp", tool_id))
        name = row["name"]
        config = {k: v for k, v in row["config"].items() if k not in _SECRET_CONFIG_KEYS}
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise HTTPException(400, "cần tên cho MCP")
        if body.config is not None:
            config = {**config, **dict(body.config)}
            config = {k: v for k, v in config.items() if k not in _SECRET_CONFIG_KEYS}
            _validate_mcp_config(row["kind"], config)
        overrides = None
        if body.auth_secret:
            if row["kind"] != "remote":
                raise HTTPException(400, "auth_secret chỉ dùng cho remote MCP")
            write_secret(engine.secret_path(ctx.state_dir, tool_id), body.auth_secret,
                         sealer=ctx.sealer)
            overrides = {"mcp": {tool_id: {"has_auth": True,
                                           "updated_at": engine.utcnow_iso()}}}
        else:
            overrides = {"mcp": {tool_id: {"updated_at": engine.utcnow_iso()}}}
        changed = (engine.config_fingerprint({"kind": row["kind"], "config": config})
                   != before)
        if changed:
            # Mã chạy đã đổi: lần quét cũ hết hiệu lực — xóa khỏi store để
            # gương cũng mất last_scan + scan_fingerprint, cổng Bật bắt quét lại.
            store.clear_scans("mcp", tool_id)
        try:
            store.upsert_mcp(name, row["kind"], config, item_id=tool_id,
                             env=dict(row["env"]), tools=list(row["tools"]),
                             connection_status=row["connection_status"],
                             enabled=False if changed else bool(row["enabled"]))
        except ConnectStoreError as exc:
            raise HTTPException(400, str(exc)) from exc
        updated = engine.find_tool(sync(overrides=overrides), "mcp", tool_id)
        audit(session, "connect.mcp.update", tool_id,
              {"rescan_required": changed, "name": name})
        return engine.public_tool(updated)

    @router.put("/skills/{tool_id}")
    async def update_skill(tool_id: str, body: SkillUpdateIn, request: Request):
        session = auth(request)
        adopt()
        row = store.get_skill(tool_id)
        if row is None:
            raise HTTPException(404, f"không có tool {tool_id}")
        tool = get_tool("skills", tool_id)
        before = engine.config_fingerprint(tool)
        name = row["name"]
        path = row["source_path"]
        config = dict(tool.get("config", {}) or {})
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise HTTPException(400, "cần tên cho skill")
        if body.path is not None:
            path = body.path.strip()
            if not path or not Path(path).is_dir():
                raise HTTPException(400, f"skill path không phải thư mục: {path!r}")
            config["path"] = path
        if body.scanner is not None:
            config["scanner"] = body.scanner.strip()
        changed = (engine.config_fingerprint({"kind": "skill", "config": config})
                   != before)
        if changed:
            store.clear_scans("skill", tool_id)
        try:
            store.upsert_skill(name, path, item_id=tool_id,
                               description=row["description"], version=row["version"],
                               enabled=False if changed else bool(row["enabled"]))
        except ConnectStoreError as exc:
            raise HTTPException(400, str(exc)) from exc
        overrides = {"skills": {tool_id: {"updated_at": engine.utcnow_iso()}}}
        updated = engine.find_tool(sync(overrides=overrides), "skills", tool_id)
        audit(session, "connect.skill.update", tool_id,
              {"rescan_required": changed, "name": name})
        return engine.public_tool(updated)

    # ------------------------------------------------------------------ upload skill
    @router.post("/skills/upload")
    async def upload_skill(request: Request, file: UploadFile = File(...)):
        session = auth(request)
        filename = (file.filename or "").strip()
        suffix = Path(filename).suffix.lower()
        if suffix not in (".md", ".zip"):
            raise HTTPException(400, "chỉ nhận file skill .md hoặc .zip")
        data = await file.read()
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(400, f"file quá {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        tool_id = engine.new_tool_id()
        skill_dir = ctx.state_dir / "connect" / "skills" / tool_id
        try:
            if suffix == ".md":
                text = _decode_utf8(data, filename)
                meta = _extract_skill_metadata(text, Path(filename).stem or "skill")
                skill_dir.mkdir(parents=True)
                (skill_dir / "SKILL.md").write_text(text, encoding="utf-8")
            else:
                meta, text = _extract_zip_skill(data, skill_dir, filename)
        except HTTPException:
            raise
        except (OSError, ValueError) as exc:
            raise HTTPException(400, f"không đọc được file skill: {exc}") from exc
        config: dict = {"path": str(skill_dir), "scanner": engine.DEFAULT_SKILL_SCANNER,
                        "source": "upload", "filename": filename}
        if meta.get("description"):
            config["description"] = meta["description"]
        if meta.get("version"):
            config["version"] = meta["version"]
        try:
            store.upsert_skill(meta["name"], str(skill_dir), item_id=tool_id,
                               description=meta.get("description") or "",
                               version=meta.get("version") or "", enabled=False)
        except ConnectStoreError as exc:
            raise HTTPException(400, str(exc)) from exc
        # Ghi gương để engine.scan_tool thấy được skill (nó đọc tools.json),
        # giữ nguyên config đầy đủ (source/filename) mà store không mô hình.
        sync(overrides={"skills": {tool_id: {"config": config, "lock": None}}})
        # Quét ngay lúc thêm (bắt buộc trước khi bật): fail-closed khi scanner
        # chưa có — xem docstring module về "chưa kiểm trên scanner thật".
        report = await asyncio.to_thread(engine.scan_tool, ctx.state_dir, tool_id,
                                         collection="skills")
        adopt()  # nhận last_scan + scan_fingerprint engine vừa ghi vào gương
        tool = get_tool("skills", tool_id)
        audit(session, "connect.skill.upload", tool_id,
              {"filename": filename, "verdict": report.verdict})
        return {"tool": engine.public_tool(tool), "scan": report.to_dict()}

    # ------------------------------------------------------------------ platforms tự thêm
    @router.get("/platforms/custom")
    async def list_custom_platforms(request: Request):
        auth(request)
        adopt()
        return [dict(p) for p in merged().get("platforms", [])
                if p.get("id") not in _CATALOGUE_IDS]

    @router.post("/platforms")
    async def add_platform(body: PlatformCreateIn, request: Request):
        session = auth(request)
        name, api_url = body.name.strip(), body.api_url.strip()
        if not name:
            raise HTTPException(400, "cần tên cho platform")
        _require_https_url(api_url)
        api_key = body.api_key.strip() if body.api_key is not None else None
        if body.api_key is not None and not api_key:
            raise HTTPException(400, "API key trống")
        if api_key and getattr(ctx, "sealer", None) is None:
            raise HTTPException(
                503, "chưa cấu hình khóa web (sealer) nên không niêm phong được API key")
        platform_id = engine.new_tool_id()
        try:
            store.upsert_platform(platform_id, name, api_url,
                                  status="configured" if api_key else "not_configured")
            if api_key:
                # Niêm phong vào file riêng 0600, store chỉ giữ ref + cờ —
                # key không vào DB, không vào tools.json, không vào response.
                store.set_platform_api_key(platform_id, api_key)
        except ConnectStoreError as exc:
            raise HTTPException(400, str(exc)) from exc
        platform = next(p for p in sync()["platforms"] if p["id"] == platform_id)
        audit(session, "connect.platform.create", platform_id,
              {"name": name, "has_api_key": bool(api_key)})
        return dict(platform)

    @router.get("/platforms/{platform_id}")
    async def get_platform(platform_id: str, request: Request):
        auth(request)
        adopt()
        return _public_platform(ctx, store, platform_id)

    @router.put("/platforms/{platform_id}")
    async def update_platform(platform_id: str, body: PlatformUpdateIn, request: Request):
        session = auth(request)
        adopt()
        row = store.get_platform(platform_id)
        if row is None:
            raise HTTPException(404, f"không có platform {platform_id}")
        if platform_id in _CATALOGUE_IDS:
            raise HTTPException(400, "platform catalogue (github/ntfy/drive/docs) "
                                     "không sửa ở đây — chỉ sửa platform tự thêm")
        name, api_url = row["name"], row["api_url"]
        overrides: dict = {"platforms": {platform_id: {
            "updated_at": engine.utcnow_iso()}}}
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise HTTPException(400, "cần tên cho platform")
        if body.api_url is not None:
            api_url = body.api_url.strip()
            _require_https_url(api_url)
            # Đổi địa chỉ thì lần kiểm cũ hết giá trị (giữ nguyên API key đã niêm phong).
            overrides["platforms"][platform_id]["last_check"] = None
        try:
            store.upsert_platform(platform_id, name, api_url, status=row["status"])
        except ConnectStoreError as exc:
            raise HTTPException(400, str(exc)) from exc
        platform = next(p for p in sync(overrides=overrides)["platforms"]
                        if p["id"] == platform_id)
        audit(session, "connect.platform.update", platform_id, {})
        return dict(platform)

    @router.delete("/platforms/{platform_id}")
    async def delete_platform(platform_id: str, request: Request):
        session = auth(request)
        adopt()
        row = store.get_platform(platform_id)
        if row is None:
            raise HTTPException(404, f"không có platform {platform_id}")
        if platform_id in _CATALOGUE_IDS:
            raise HTTPException(400, "platform catalogue không xóa được")
        # Xóa row + lần quét + file key đã niêm phong; gương cũng rời mục này
        # (gương bỏ platform tự thêm không còn trong store).
        store.delete_platform(platform_id)
        sync()
        audit(session, "connect.platform.delete", platform_id, {})
        return {"deleted": platform_id}

    @router.post("/platforms/{platform_id}/enable")
    async def enable_platform(platform_id: str, request: Request):
        session = auth(request)
        adopt()
        _public_platform(ctx, store, platform_id)  # 404 khi không có
        store.set_platform_runtime(platform_id, enabled=True,
                                   template=_catalogue_entry(platform_id))
        platform = next(p for p in merged()["platforms"] if p["id"] == platform_id)
        audit(session, "connect.platform.enable", platform_id, {})
        return dict(platform)

    @router.post("/platforms/{platform_id}/disable")
    async def disable_platform(platform_id: str, request: Request):
        session = auth(request)
        adopt()
        _public_platform(ctx, store, platform_id)  # 404 khi không có
        store.set_platform_runtime(platform_id, enabled=False,
                                   template=_catalogue_entry(platform_id))
        platform = next(p for p in merged()["platforms"] if p["id"] == platform_id)
        audit(session, "connect.platform.disable", platform_id, {})
        return dict(platform)

    @router.post("/platforms/{platform_id}/test")
    async def test_platform(platform_id: str, request: Request):
        session = auth(request)
        adopt()
        public = _public_platform(ctx, store, platform_id)
        url, note = _platform_check_url(ctx, public)
        result = await asyncio.to_thread(_probe_api_url, url)
        result["url"] = url
        if note:
            result["note"] = note
        result["checked_at"] = engine.utcnow_iso()
        last_check = {k: result[k] for k in ("ok", "status", "checked_at", "url")
                      if k in result}
        if result.get("error"):
            last_check["error"] = result["error"]
        store.set_platform_runtime(platform_id, last_check=last_check,
                                   template=_catalogue_entry(platform_id))
        audit(session, "connect.platform.test", platform_id, {"ok": result["ok"]})
        return result

    return router


def _require_https_url(url: str) -> None:
    if not isinstance(url, str) or not url.startswith("https://"):
        raise HTTPException(400, "địa chỉ API phải dùng https://")


def _catalogue_entry(platform_id: str) -> dict | None:
    """Mục catalogue gốc (để store tạo entry runtime khi chưa có mục đã lưu)."""
    return next((dict(e) for e in PLATFORM_CATALOGUE if e["id"] == platform_id), None)


def _public_platform(ctx, store, platform_id: str) -> dict:
    """Một platform nhìn từ browser: catalogue + phần đã lưu gộp lại (cùng luật
    với inventory của router Gói 5), hoặc platform tự thêm. Nguồn là gương
    store (``merged_registry``) — không đọc ``tools.json`` trực tiếp."""
    merged = store.merged_registry(catalogue_ids=_CATALOGUE_IDS)
    for entry in PLATFORM_CATALOGUE:
        if entry["id"] != platform_id:
            continue
        item = dict(entry)
        stored = next((p for p in merged.get("platforms", [])
                       if p.get("id") == platform_id), None)
        if stored:
            item.update({k: v for k, v in stored.items() if k != "id"})
        item["status"] = item.get("status") or _platform_status(ctx, platform_id)
        return item
    stored = next((p for p in merged.get("platforms", [])
                   if p.get("id") == platform_id), None)
    if stored is not None:
        return dict(stored)
    raise HTTPException(404, f"không có platform {platform_id}")


def _platform_check_url(ctx, public: dict) -> tuple[str, str]:
    """Địa chỉ ``test`` sẽ GET tới + ghi chú cho UI. Platform tự thêm: chính
    ``api_url`` đã lưu. Catalogue: địa chỉ công khai của hãng; ntfy: root của
    server đã cấu hình (không GET topic URL)."""
    platform_id = public.get("id", "")
    config = public.get("config", {}) or {}
    stored_url = config.get("api_url") or config.get("url")
    if stored_url:
        return str(stored_url), ""
    if platform_id == "ntfy":
        ref = None
        try:
            ref = ctx.config().notify.ntfy
        except Exception:
            ref = None
        if not ref:
            raise HTTPException(400, "ntfy chưa cấu hình — cấu hình notify.ntfy trước")
        try:
            topic_url = resolve_secret(ref)
        except Exception as exc:
            raise HTTPException(400, f"không đọc được địa chỉ ntfy đã cấu hình: {exc}") from exc
        parts = urllib.parse.urlsplit(topic_url)
        if parts.scheme != "https" or not parts.netloc:
            raise HTTPException(400, "địa chỉ ntfy đã cấu hình không phải https URL")
        root = f"{parts.scheme}://{parts.netloc}/"
        return root, "chỉ kiểm server ntfy có trả lời không, không đọc topic"
    url = PLATFORM_CHECK_URLS.get(platform_id)
    if url:
        return url, "chỉ kiểm máy chủ có trả lời không, không kiểm credential"
    raise HTTPException(400, "platform này chưa cấu hình địa chỉ API — nhập api_url trước")


def _probe_api_url(url: str, *, timeout: int = PROBE_TIMEOUT_SECONDS) -> dict:
    """GET tới một địa chỉ API và trả ``{ok, status, ms}``. Mọi mã HTTP trả về
    (kể cả 401/404) đều tính là tới được — chứng tỏ máy chủ + TLS đều sống;
    chỉ lỗi mạng/TLS/timeout mới là không tới được. Không gửi secret nào."""
    started = time.monotonic()
    request = urllib.request.Request(url, headers={"User-Agent": "Kite-connect/1.0"},
                                     method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            response.read(1024)  # chạm vào body để chắc response thật sự về
    except urllib.error.HTTPError as exc:
        status = exc.code  # máy chủ trả lời rồi (dù là lỗi HTTP) -> tới được
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "status": None, "ms": round((time.monotonic() - started) * 1000),
                "error": str(exc)[:300]}
    return {"ok": True, "status": status, "ms": round((time.monotonic() - started) * 1000)}


# ------------------------------------------------------------------ upload: đọc skill

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", re.DOTALL)
_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


def _decode_utf8(data: bytes, filename: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(400, f"file {filename!r} không phải UTF-8: {exc}") from exc


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Frontmatter YAML tối giản: chỉ đọc các dòng ``key: value`` vô định dạng ở
    cấp cao nhất (đủ cho name/description/version), không cần parser YAML đầy đủ."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line or line.startswith((" ", "\t")):
            continue
        key, value = line.split(":", 1)
        key, value = key.strip().lower(), value.strip().strip("\"'")
        if key and value:
            fields[key] = value
    return fields, text[match.end():]


def _extract_skill_metadata(text: str, fallback_name: str) -> dict:
    """Tên/mô tả/phiên bản từ nội dung skill. Version KHÔNG có trong nội dung thì
    để trống (None) — không bịa version."""
    fields, body = _parse_frontmatter(text)
    heading = _HEADING_RE.search(body)
    name = fields.get("name") or (heading.group(1).strip() if heading else "") or fallback_name
    description = fields.get("description") or ""
    if not description:
        # Đoạn văn đầu tiên sau frontmatter/tiêu đề (bỏ tiêu đề, code fence, list).
        paragraph: list[str] = []
        in_fence = False
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if not stripped or stripped.startswith(("#", "-", "*", ">")):
                if paragraph:
                    break
                continue
            paragraph.append(stripped)
            if len(" ".join(paragraph)) >= 200:
                break
        description = " ".join(paragraph)[:300]
    version = fields.get("version") or None
    return {"name": name.strip()[:80], "description": description.strip(),
            "version": version}


def _extract_zip_skill(data: bytes, skill_dir: Path, filename: str) -> tuple[dict, str]:
    """Giải nén skill .zip một cách an toàn (chặn zip-slip, giới hạn số file và
    dung lượng) rồi trích metadata từ SKILL.md (hoặc file .md đầu tiên)."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise HTTPException(400, f"file {filename!r} không phải zip hợp lệ: {exc}") from exc
    members = [info for info in archive.infolist() if not info.is_dir()]
    if not members:
        raise HTTPException(400, f"zip {filename!r} không có file nào")
    if len(members) > MAX_ZIP_FILES:
        raise HTTPException(400, f"zip có hơn {MAX_ZIP_FILES} file — từ chối")
    total = sum(info.file_size for info in members)
    if total > MAX_SKILL_DIR_BYTES:
        raise HTTPException(400, "skill giải nén quá 10 MB — từ chối")
    md_names = [info.filename for info in members
                if Path(info.filename).suffix.lower() == ".md"]
    if not md_names:
        raise HTTPException(400, "skill .zip phải có ít nhất một file .md")
    skill_dir.mkdir(parents=True)
    for info in members:
        if info.file_size > MAX_ZIP_FILE_BYTES:
            raise HTTPException(400, f"file {info.filename!r} trong zip quá 5 MB")
        target = (skill_dir / info.filename).resolve()
        if skill_dir.resolve() not in target.parents and target != skill_dir.resolve():
            raise HTTPException(400, f"zip chứa đường dẫn thoát ra ngoài: {info.filename!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("wb") as dest:
            dest.write(source.read())
    main = "SKILL.md" if "SKILL.md" in md_names else sorted(md_names)[0]
    text = _decode_utf8((skill_dir / main).read_bytes(), main)
    meta = _extract_skill_metadata(text, Path(filename).stem or "skill")
    return meta, text
