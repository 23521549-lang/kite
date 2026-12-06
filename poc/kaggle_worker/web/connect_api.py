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
  PUT MCP nhận thêm ``kind`` để đổi loại tại chỗ (vd mục ``npx`` dạng
  source chuyển sang package, không phải xóa + thêm lại): config bị kiểm
  theo luật của kind đích, khóa mã-chạy của kind cũ bị gỡ khỏi config,
  và đổi kind luôn vô hiệu lần quét + tắt mục như đổi mã chạy (``kind``
  nằm trong ``config_fingerprint``). Rời kind remote thì token
  Authorization đã niêm phong bị gỡ cùng cờ ``has_auth``.
  Riêng biến môi trường MCP là secret niêm phong (F1): response không bao
  giờ chứa giá trị env (chỉ ``env_keys``); PUT gộp ``config.env`` lên env
  cũ — giá trị rỗng = giữ nguyên, chỉ giá trị khác rỗng mới thay — và sửa
  env riêng không vô hiệu lần quét cũ.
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
import http.client
import io
import re
import shutil
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from .. import connect as engine
from ..config import resolve_secret
from .connect import (PLATFORM_CATALOGUE, _clean_mcp_source_path, _clean_skill_source_path,
                      _platform_status)
from .connect_store import ConnectStore, ConnectStoreError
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


# Khóa config quyết định mã chạy theo từng kind MCP: khi PUT đổi kind,
# khóa quét của config cũ chỉ sống sót khi thuộc cả hai kind (local<->
# source dùng chung command/path) để mục không mang lệnh/path/package
# của loại cũ sang loại mới — trường bắt buộc của kind mới vì thế phải
# đến từ payload (thiếu thì ``_validate_mcp_config`` trả 400).
# ``_MCP_SCANNED_CONFIG_KEYS`` khớp ``engine._SCANNED_CONFIG_KEYS`` (các
# khóa fingerprint quét băm); khóa ngoài tập này (vd ``env`` đã tách
# riêng) không bị gỡ khi đổi kind.
_MCP_KIND_CONFIG_KEYS = {
    "local": {"command", "path"},
    "source": {"command", "path"},
    "package": {"package", "version", "ecosystem", "registry", "server_command"},
    "remote": {"url"},
}
_MCP_SCANNED_CONFIG_KEYS = frozenset(
    {"command", "path", "url", "package", "version", "ecosystem",
     "registry", "server_command", "scanner"})


class McpUpdateIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    # Đổi loại MCP tại chỗ (local|source|package|remote); vắng mặt = giữ
    # kind cũ. Kind lạ bị route trả 400, không lưu gì.
    kind: str | None = Field(default=None, max_length=20)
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
        """Cùng luật với route thêm MCP (web/connect.py), áp trên kind đích
        (PUT có thể đổi kind): local/source cần command và path mã nguồn
        (nếu khai) phải là thư mục thật, không phải thư mục hệ thống, và
        được lưu dạng tuyệt đối (path tương đối quy theo state dir — xem
        ``_clean_mcp_source_path``), package cần spec ghim + registry
        chính thức, remote cần https. Path rỗng = gỡ path (mục quay về
        không khai path, quét sẽ fail source-missing)."""
        if kind in ("local", "source"):
            command = config.get("command")
            if (not isinstance(command, list) or not command
                    or not all(isinstance(p, str) and p for p in command)):
                raise HTTPException(400, "MCP local cần config.command là danh sách lệnh")
            _clean_mcp_source_path(config, ctx.state_dir)
        elif kind == "package":
            ecosystem = config.get("ecosystem", "npm")
            if isinstance(ecosystem, str):
                ecosystem = ecosystem.strip().lower()
            registry = config.get("registry") or (
                engine.OFFICIAL_NPM_REGISTRY if ecosystem == "npm"
                else engine.OFFICIAL_PYPI_REGISTRY)
            # Lưu ecosystem đã chuẩn hóa tường minh (npm|pypi): config
            # không còn phụ thuộc mặc định "npm" ở các tầng đọc sau, và
            # mục PyPI (uvx) đọc lại đúng ecosystem của nó.
            config["ecosystem"] = ecosystem
            config["registry"] = registry
            try:
                engine.validate_package_spec(ecosystem, config.get("package", ""),
                                             config.get("version", ""), registry)
            except engine.ConnectError as exc:
                raise HTTPException(400, str(exc)) from exc
        elif kind == "remote":
            url = config.get("url", "")
            if not isinstance(url, str) or not url.strip():
                raise HTTPException(400, "remote MCP phải dùng https://")
            cleaned = url.strip()
            if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
                raise HTTPException(400, "địa chỉ remote MCP không hợp lệ")
            from urllib.parse import urlsplit

            try:
                parts = urlsplit(cleaned)
                _ = parts.port
            except ValueError:
                raise HTTPException(400, "địa chỉ remote MCP không hợp lệ") from None
            if parts.scheme != "https":
                raise HTTPException(400, "remote MCP phải dùng https://")
            if parts.username or parts.password or "@" in parts.netloc:
                raise HTTPException(
                    400, "địa chỉ remote MCP không được nhúng credential "
                         "(dùng auth_secret riêng)")
            if not parts.hostname:
                raise HTTPException(400, "địa chỉ remote MCP không hợp lệ")
            config["url"] = cleaned
        else:
            raise HTTPException(400, f"kind MCP không hỗ trợ: {kind!r}")

    # ------------------------------------------------------------------ get một mục
    @router.get("/mcp/{tool_id}")
    async def get_mcp(tool_id: str, request: Request):
        auth(request)
        adopt()
        return engine.public_tool(get_tool("mcp", tool_id), ctx.state_dir)

    @router.get("/skills/{tool_id}")
    async def get_skill(tool_id: str, request: Request):
        auth(request)
        adopt()
        return engine.public_tool(get_tool("skills", tool_id), ctx.state_dir)

    # ------------------------------------------------------------------ sửa MCP / skill
    @router.put("/mcp/{tool_id}")
    async def update_mcp(tool_id: str, body: McpUpdateIn, request: Request):
        session = auth(request)
        adopt()
        row = store.get_mcp(tool_id)
        if row is None:
            raise HTTPException(404, f"không có tool {tool_id}")
        current_tool = get_tool("mcp", tool_id)
        before = engine.config_fingerprint(current_tool)
        # Nội dung mã nguồn đã đổi (hoặc thư mục đã mất) sau lần quét đạt
        # gần nhất: lần quét cũ không còn bao mã hiện tại — PUT này (kể cả
        # chỉ đổi tên) phải vô hiệu lần quét + tắt mục như một lần đổi mã,
        # không để mục vẫn "đã bật" trên mã chưa quét.
        stale_code = engine.code_hash_stale(current_tool, ctx.state_dir)
        # F2: PUT đổi được kind tại chỗ (mục npx dạng source chuyển sang
        # package thay vì xóa + thêm lại). Kind vắng mặt = giữ kind cũ;
        # kind lạ = 400 ngay, không lưu gì.
        new_kind = row["kind"]
        if body.kind is not None:
            new_kind = body.kind.strip()
            if new_kind not in _MCP_KIND_CONFIG_KEYS:
                raise HTTPException(400, f"kind MCP không hỗ trợ: {body.kind!r}")
        kind_changed = new_kind != row["kind"]
        name = row["name"]
        config = engine.strip_secret_keys(dict(row["config"]))
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise HTTPException(400, "cần tên cho MCP")
        env_updates = None
        if kind_changed:
            # Gỡ khóa mã-chạy của kind cũ khỏi config nền: khóa quét chỉ
            # sống sót khi thuộc cả kind cũ lẫn kind mới (local<->source
            # dùng chung command/path) — trường bắt buộc của kind mới
            # phải đến từ payload, thiếu thì validate dưới trả 400 thay
            # vì lặng lẽ dùng lại lệnh/version của loại cũ.
            shared = (_MCP_KIND_CONFIG_KEYS.get(row["kind"], set())
                      & _MCP_KIND_CONFIG_KEYS[new_kind])
            config = {k: v for k, v in config.items()
                      if k not in _MCP_SCANNED_CONFIG_KEYS or k in shared}
        if body.config is not None:
            config = {**config, **dict(body.config)}
            config = engine.strip_secret_keys(config)
            if kind_changed:
                # Khóa quét lạc trong payload (không thuộc kind đích)
                # cũng bị gỡ để config đích chỉ chứa khóa của kind mới.
                keep = _MCP_KIND_CONFIG_KEYS[new_kind]
                config = {k: v for k, v in config.items()
                          if k not in _MCP_SCANNED_CONFIG_KEYS or k in keep}
        if new_kind in ("package", "remote"):
            # Chuẩn hóa path lạc (cùng luật route thêm): ``path`` chỉ có
            # nghĩa với MCP local/source; package/remote bỏ qua path gửi
            # kèm (form có thể gửi path cũ khi đổi kind) và gỡ path lạc
            # đã lưu từ trước, để path không lọt vào fingerprint gây
            # quét lại oan. Gỡ trước khi so fingerprint bên dưới nên gửi
            # path lạc lên mục sạch không tính là mã đã đổi.
            config.pop("path", None)
        if body.config is not None or kind_changed:
            if (new_kind == "package" and isinstance(body.config, dict)
                    and "ecosystem" in body.config and "registry" not in body.config):
                # Đổi ecosystem mà không gửi registry: registry trong
                # config gộp là của ecosystem cũ — bỏ để validate suy
                # lại registry chính thức của ecosystem mới (npm<->pypi
                # chọn được). Registry gửi tường minh thì giữ nguyên và
                # bị kiểm như cũ (registry lạ vẫn 400).
                config.pop("registry", None)
            _validate_mcp_config(new_kind, config)
            if isinstance(config.get("env"), dict):
                # Tách env ra khỏi config: env không gộp kiểu thay-thế mà
                # gộp kiểu niêm phong (xem dưới) — và ``upsert_mcp`` cũng
                # không lưu ``env`` trong config nữa.
                env_updates = config.pop("env")
        # F1 — env là secret niêm phong như auth header: FE chỉ gửi giá trị
        # MỚI (ô trống = giữ nguyên, như mẫu "để trống = giữ nguyên" của
        # Header Authorization). Gộp cập nhật lên env cũ thay vì thay thế:
        # giá trị rỗng/None hoặc key vắng mặt đều giữ nguyên giá trị cũ;
        # chỉ giá trị khác rỗng mới thay; key mới với giá trị rỗng thì
        # không tạo biến rỗng. Env quyết định mã chạy như command
        # (LD_PRELOAD/PYTHONPATH/NODE_OPTIONS...) nên sửa env — thêm biến
        # hay đổi giá trị — cũng vô hiệu lần quét cũ và tắt mục như sửa
        # command: fingerprint chứa TÊN biến (không chứa giá trị niêm
        # phong), và handler này so env đã gộp với env cũ để bắt cả đổi
        # giá trị cùng tên.
        old_env = dict(row["env"])
        legacy_env = row["config"].get("env")
        if isinstance(legacy_env, dict):
            old_env.update({str(k): v for k, v in legacy_env.items()})
        new_env = dict(old_env)
        if env_updates is not None:
            for key, value in env_updates.items():
                key = str(key)
                if value is None or (isinstance(value, str) and value == ""):
                    continue  # giữ nguyên (key cũ còn, key mới không tạo)
                new_env[key] = value if isinstance(value, str) else str(value)
        # Đổi host remote (cùng kind, không gửi token mới): token đã niêm
        # phong thuộc về endpoint cũ — không mang sang host mới. Cùng host
        # đổi path thì giữ token ("để trống = giữ nguyên" vẫn đúng trong
        # cùng một endpoint); gửi auth_secret mới thì token mới thay thế
        # cho đúng host mới nên không gỡ.
        token_dropped = False
        if new_kind == "remote" and row["kind"] == "remote" and not body.auth_secret:
            old_host = _url_host(row["config"].get("url"))
            new_host = _url_host(config.get("url"))
            token_dropped = new_host is not None and old_host != new_host
        overrides = None
        if body.auth_secret and not body.auth_secret.strip():
            raise HTTPException(
                400, "auth_secret trống — bỏ trống hẳn hoặc nhập token thật")
        if body.auth_secret:
            if new_kind != "remote":
                raise HTTPException(400, "auth_secret chỉ dùng cho remote MCP")
            write_secret(engine.secret_path(ctx.state_dir, tool_id), body.auth_secret,
                         sealer=ctx.sealer)
            overrides = {"mcp": {tool_id: {"has_auth": True,
                                           "updated_at": engine.utcnow_iso()}}}
        else:
            overrides = {"mcp": {tool_id: {"updated_at": engine.utcnow_iso()}}}
            if (kind_changed and row["kind"] == "remote") or token_dropped:
                # Rời kind remote, hoặc đổi host remote: token Authorization
                # đã niêm phong thuộc về endpoint cũ — cờ has_auth tắt ở
                # gương và file secret bị gỡ sau khi upsert thành công
                # (dưới), để token không lặng lẽ áp sang endpoint khác.
                overrides["mcp"][tool_id]["has_auth"] = False
        # ``kind`` nằm trong fingerprint nên đổi kind luôn tính là mã đã
        # đổi, kể cả local<->source cùng lệnh chạy. Mã nguồn đổi nội dung
        # ngoài API (stale_code) cũng tính là mã đã đổi. Env đã gộp khác
        # env cũ (thêm biến hoặc đổi giá trị) cũng là mã đã đổi — env
        # nằm ngoài ``config`` ở đây nên phải đưa vào fingerprint tường
        # minh, không thì mục có env sẽ reset oan mỗi PUT.
        changed = (engine.config_fingerprint(
                       {"kind": new_kind, "config": config, "env": new_env})
                   != before or stale_code or new_env != old_env)
        if changed:
            # Mã chạy đã đổi: lần quét cũ hết hiệu lực — xóa khỏi store để
            # gương cũng mất last_scan + scan_fingerprint, cổng Bật bắt quét lại.
            store.clear_scans("mcp", tool_id)
        try:
            store.upsert_mcp(name, new_kind, config, item_id=tool_id,
                             env=new_env, tools=list(row["tools"]),
                             connection_status=row["connection_status"],
                             enabled=False if changed else bool(row["enabled"]))
        except ConnectStoreError as exc:
            raise HTTPException(400, str(exc)) from exc
        if (kind_changed and row["kind"] == "remote") or token_dropped:
            try:
                engine.secret_path(ctx.state_dir, tool_id).unlink()
            except OSError:
                pass
        updated = engine.find_tool(sync(overrides=overrides), "mcp", tool_id)
        audit(session, "connect.mcp.update", tool_id,
              {"rescan_required": changed, "name": name,
               "kind": new_kind, "kind_changed": kind_changed,
               "token_dropped": token_dropped})
        return engine.public_tool(updated, ctx.state_dir)

    @router.put("/skills/{tool_id}")
    async def update_skill(tool_id: str, body: SkillUpdateIn, request: Request):
        session = auth(request)
        adopt()
        row = store.get_skill(tool_id)
        if row is None:
            raise HTTPException(404, f"không có tool {tool_id}")
        tool = get_tool("skills", tool_id)
        before = engine.config_fingerprint(tool)
        # Nội dung skill đã đổi sau lần quét đạt: vô hiệu lần quét như đổi
        # mã (xem PUT MCP) — đổi tên không giữ được lần quét cũ.
        stale_code = engine.code_hash_stale(tool, ctx.state_dir)
        name = row["name"]
        path = row["source_path"]
        config = dict(tool.get("config", {}) or {})
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise HTTPException(400, "cần tên cho skill")
        if body.path is not None:
            path = _clean_skill_source_path(body.path, ctx.state_dir)
            config["path"] = path
        elif path.strip():
            # Path đã lưu từ trước bản cứng hóa có thể là tương đối (theo
            # cwd) hoặc thư mục hệ thống: chuẩn hóa như route thêm để PUT
            # không giữ path mong manh — cùng stance với PUT MCP. Path
            # rỗng (dữ liệu hỏng) giữ nguyên: quét sẽ fail skill-missing
            # như trước, không chặn một lần đổi tên vì dữ liệu cũ.
            path = _clean_skill_source_path(path, ctx.state_dir)
            config["path"] = path
        if body.scanner is not None:
            config["scanner"] = body.scanner.strip()
        changed = (engine.config_fingerprint({"kind": "skill", "config": config})
                   != before or stale_code)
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
        return engine.public_tool(updated, ctx.state_dir)

    # ------------------------------------------------------------------ upload skill
    @router.post("/skills/upload")
    async def upload_skill(request: Request, file: UploadFile = File(...)):
        session = auth(request)
        filename = (file.filename or "").strip()
        suffix = Path(filename).suffix.lower()
        if suffix not in (".md", ".zip"):
            raise HTTPException(400, "chỉ nhận file skill .md hoặc .zip")
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(400, f"file quá {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        tool_id = engine.new_tool_id()
        skill_dir = ctx.state_dir / "connect" / "skills" / tool_id
        try:
            if suffix == ".md":
                text = _decode_utf8(data, filename)
                if not text.strip():
                    raise HTTPException(
                        400, "file skill rỗng — cần nội dung Markdown")
                meta = _extract_skill_metadata(text, Path(filename).stem or "skill")
                skill_dir.mkdir(parents=True)
                (skill_dir / "SKILL.md").write_text(text, encoding="utf-8")
            else:
                meta, text = _extract_zip_skill(data, skill_dir, filename)
        except HTTPException:
            shutil.rmtree(skill_dir, ignore_errors=True)
            raise
        except (OSError, ValueError) as exc:
            shutil.rmtree(skill_dir, ignore_errors=True)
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
        return {"tool": engine.public_tool(tool, ctx.state_dir), "scan": report.to_dict()}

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
        # Catalogue platforms are read-only here whether or not a runtime
        # row exists yet: 400 (wrong operation), never 404.
        if platform_id in _CATALOGUE_IDS:
            raise HTTPException(400, "platform catalogue (github/ntfy/drive/docs) "
                                     "không sửa ở đây — chỉ sửa platform tự thêm")
        row = store.get_platform(platform_id)
        if row is None:
            raise HTTPException(404, f"không có platform {platform_id}")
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
        if platform_id in _CATALOGUE_IDS:
            raise HTTPException(400, "platform catalogue không xóa được")
        row = store.get_platform(platform_id)
        if row is None:
            raise HTTPException(404, f"không có platform {platform_id}")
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


def _url_host(url) -> tuple[str, int] | None:
    """(hostname, effective port) of an https URL, or None when the URL
    does not parse to a host. The remote-token rule compares this pair:
    a token sealed for one host must never travel to another."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        port = parts.port or 443
    except ValueError:
        return None
    if not host:
        return None
    return (host.lower(), port)


def _require_https_url(url: str) -> None:
    """An https API URL with a host and no embedded credentials.

    The stored URL is shown on the platform card and used for probing,
    so a credential baked into it would be stored and echoed; the key
    belongs in the sealed API-key file instead."""
    if not isinstance(url, str) or not url.strip():
        raise HTTPException(400, "địa chỉ API phải dùng https://")
    cleaned = url.strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        raise HTTPException(400, "địa chỉ API không hợp lệ")
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError:
        raise HTTPException(400, "địa chỉ API không hợp lệ") from None
    if parts.scheme != "https":
        raise HTTPException(400, "địa chỉ API phải dùng https://")
    if parts.username or parts.password or "@" in parts.netloc:
        raise HTTPException(
            400, "địa chỉ API không được nhúng credential (dùng API key riêng)")
    if not parts.hostname:
        raise HTTPException(400, "địa chỉ API không hợp lệ")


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
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Kite-connect/1.0"},
                                         method="GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            response.read(1024)  # chạm vào body để chắc response thật sự về
    except urllib.error.HTTPError as exc:
        status = exc.code  # máy chủ trả lời rồi (dù là lỗi HTTP) -> tới được
    except (urllib.error.URLError, TimeoutError, OSError, ValueError,
            http.client.HTTPException) as exc:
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
    """Giải nén skill .zip một cách an toàn rồi trích metadata từ SKILL.md
    (hoặc file .md đầu tiên).

    Mọi member được kiểm TRƯỚC khi ghi file đầu tiên (zip-slip, symlink,
    trần khai báo) nên zip hỏng bị từ chối nguyên vẹn, không để lại thư mục
    dở dang. Việc ghi đếm byte thật theo stream (header khai gian nhỏ hơn
    stream thật vẫn bị cắt đúng trần), và zip lỗi giữa chừng (CRC, stream
    cụt) thành 400 có lý do thay vì 500 — cùng luật với giải nén bench
    (``bench_api._extract_zip_safely``). Mọi thất bại đều dọn thư mục skill."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise HTTPException(400, f"file {filename!r} không phải zip hợp lệ: {exc}") from exc
    with archive:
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
        root = skill_dir.resolve()
        plan: list[tuple[zipfile.ZipInfo, Path]] = []
        for info in members:
            if stat.S_ISLNK(info.external_attr >> 16):
                raise HTTPException(
                    400, f"zip chứa symlink {info.filename!r}: symlink không được phép "
                         "trong skill (gói file thật thay vì link)")
            if info.file_size > MAX_ZIP_FILE_BYTES:
                raise HTTPException(400, f"file {info.filename!r} trong zip quá 5 MB")
            target = (skill_dir / info.filename).resolve()
            if root not in target.parents and target != root:
                raise HTTPException(
                    400, f"zip chứa đường dẫn thoát ra ngoài: {info.filename!r}")
            plan.append((info, target))
        skill_dir.mkdir(parents=True)
        try:
            written_total = 0
            for info, target in plan:
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info) as source, target.open("wb") as dest:
                    while True:
                        chunk = source.read(1 << 20)
                        if not chunk:
                            break
                        written += len(chunk)
                        written_total += len(chunk)
                        if (written > MAX_ZIP_FILE_BYTES
                                or written_total > MAX_SKILL_DIR_BYTES):
                            raise HTTPException(
                                400, f"file {info.filename!r} trong zip quá lớn khi "
                                     "giải nén (kích thước thật vượt giới hạn)")
                        dest.write(chunk)
        except HTTPException:
            shutil.rmtree(skill_dir, ignore_errors=True)
            raise
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError,
                zlib.error, EOFError, OSError) as exc:
            shutil.rmtree(skill_dir, ignore_errors=True)
            raise HTTPException(
                400, f"file {filename!r} lỗi khi giải nén: {exc}") from exc
    main = "SKILL.md" if "SKILL.md" in md_names else sorted(md_names)[0]
    text = _decode_utf8((skill_dir / main).read_bytes(), main)
    if not text.strip():
        shutil.rmtree(skill_dir, ignore_errors=True)
        raise HTTPException(400, f"file .md chính {main!r} trong zip rỗng")
    meta = _extract_skill_metadata(text, Path(filename).stem or "skill")
    return meta, text
