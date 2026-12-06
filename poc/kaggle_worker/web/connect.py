"""Connect API (Gói 5): the owner's tool store — MCP servers, skills, platforms.

The skill endpoints mirror the MCP family exactly (``POST /api/connect/skills``,
``POST /api/connect/skills/{id}/scan``, ``POST .../enable|disable``,
``DELETE /api/connect/skills/{id}``, ``GET /api/connect/skills/{id}/scan``) so the
frontend uses one flow for both: add -> scan -> read the report -> enable. A skill
scan fails closed until worker (a)'s evaluation registers a skill-scanner adapter.

Nothing secret ever leaves here: a remote MCP's Authorization token is sealed into
its own file with ``write_secret`` and only a ``has_auth`` flag reaches the browser.

Tương thích với ConnectStore (đợt tích hợp WAVE 2): router mở rộng
(``connect_api.py``) đọc/ghi qua ``connect_store.ConnectStore`` và chỉ giữ
``tools.json`` làm gương đọc-tương-thích. Router này vẫn đọc ``tools.json``
(inventory — nay gộp cả platform tự thêm mà gương giữ trong đó) và các route
ghi cũ vẫn ghi thẳng ``tools.json`` (store nhận lại ở request sau); riêng
route xóa cũng xóa luôn row trong store để gương không hồi sinh mục đã xóa.
Chuyển hẳn các route ghi cũ sang store là đề xuất riêng, chưa làm ở đây.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .. import connect as engine
from .workers import read_secret, write_secret

COLLECTIONS = ("mcp", "skills")


def _require_https_url(url: object) -> str:
    """An https URL with a host and no embedded credentials (remote MCP).

    The stored URL is shown on the card and used for probing, so a
    credential baked into it would be stored and echoed; the token
    belongs in the sealed auth_secret file instead."""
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
            400, "địa chỉ remote MCP không được nhúng credential (dùng auth_secret riêng)")
    if not parts.hostname:
        raise HTTPException(400, "địa chỉ remote MCP không hợp lệ")
    return cleaned

PLATFORM_CATALOGUE = [
    {"id": "github", "name": "GitHub", "kind": "platform"},
    {"id": "ntfy", "name": "ntfy", "kind": "platform"},
    {"id": "drive", "name": "Google Drive", "kind": "platform"},
    {"id": "docs", "name": "Google Docs", "kind": "platform"},
]

def _resolve_source_dir(path: str, state_dir: Path, *, label: str) -> str:
    """Chuẩn hóa một path thư mục nguồn đã khai (chuỗi không rỗng) và trả
    dạng tuyệt đối được lưu.

    Path tương đối được quy về tuyệt đối theo state dir của Kite (nơi
    config sống) thay vì cwd của tiến trình server; dạng đã chuẩn hóa
    (gộp ``.``/``..``) là dạng được lưu; thư mục hệ thống bị chặn theo
    luật dùng chung của engine (``engine.system_source_path``: gốc hệ
    thống + thư mục con của chúng, symlink/``..`` giải quyết trước khi
    so, ``/usr/local`` là ngoại lệ) — cùng luật tầng quét và store áp
    cho registry sửa tay; còn lại phải là thư mục thật. ``label`` là
    danh xưng của thứ được khai trong thông điệp lỗi (``mã nguồn MCP``
    / ``skill``). Mọi vi phạm là 400 rõ ràng ngay lúc thêm/sửa, không để
    tới lúc quét mới lộ.
    """
    candidate = engine.source_candidate(path, state_dir)
    try:
        is_dir = candidate.is_dir()
    except (OSError, ValueError):
        is_dir = False
    if not is_dir:
        raise HTTPException(400, f"đường dẫn {label} không phải thư mục: {path!r}")
    # Symlink trỏ vào thư mục hệ thống (vd link -> /etc, kể cả chuỗi
    # symlink và mẹo /proc/self/root/...) chỉ lộ ở dạng resolve — luật
    # của engine giải quyết symlink trước khi so.
    if engine.system_source_path(path, state_dir):
        raise HTTPException(
            400, f"đường dẫn {label} là thư mục hệ thống: {str(candidate)!r} "
                 f"— khai thư mục chứa {label}")
    return str(candidate)


def _clean_mcp_source_path(config: dict, state_dir: Path) -> None:
    """Chuẩn hóa + kiểm ``config["path"]`` của MCP local/source tại chỗ.

    Không khai path (vắng mặt/None/rỗng) thì giữ nguyên trạng thái không
    khai — quét sẽ fail ``source-missing`` sau. Đã khai thì áp luật của
    :func:`_resolve_source_dir`. Dùng chung cho route thêm (router này)
    và route sửa (``connect_api.py``).
    """
    path = config.get("path")
    if path is None:
        return
    if not isinstance(path, str):
        raise HTTPException(400, f"đường dẫn mã nguồn MCP không phải thư mục: {path!r}")
    path = path.strip()
    if not path:
        config.pop("path", None)
        return
    config["path"] = _resolve_source_dir(path, state_dir, label="mã nguồn MCP")


def _clean_skill_source_path(path: str, state_dir: Path) -> str:
    """Chuẩn hóa + kiểm path thư mục của skill, trả dạng tuyệt đối được lưu.

    Khác MCP ở chỗ skill bắt buộc khai path: rỗng là 400 ngay. Còn lại
    cùng luật với path mã nguồn MCP (:func:`_resolve_source_dir`): tương
    đối quy về tuyệt đối theo state dir, thư mục hệ thống bị chặn, phải
    là thư mục thật. Dùng cho route thêm (router này) và route sửa
    (``connect_api.py``).
    """
    cleaned = path.strip()
    if not cleaned:
        raise HTTPException(400, f"đường dẫn skill không phải thư mục: {path!r}")
    return _resolve_source_dir(cleaned, state_dir, label="skill")


class McpCreateIn(BaseModel):
    name: str = Field(max_length=80)
    kind: str = Field(max_length=20)          # local | source | package | remote
    config: dict = Field(default_factory=dict)
    auth_secret: str | None = Field(default=None, max_length=1000)


class SkillCreateIn(BaseModel):
    name: str = Field(max_length=80)
    path: str = Field(max_length=500)
    scanner: str | None = Field(default=None, max_length=80)


def build_router(ctx, auth) -> APIRouter:
    """Routes for one WebContext; ``auth`` is create_app's session/CSRF check."""
    router = APIRouter(prefix="/api/connect")

    def audit(session, action: str, target: str, detail: dict | None = None) -> None:
        ctx.store.audit(session.user.username, session.ip, action, target, True, detail or {})

    def load():
        return engine.load_registry(ctx.state_dir)

    # Mọi ghi registry đi qua chu trình đọc-sửa-ghi có khóa của engine
    # (``update_registry``): load -> sửa -> save dưới một khóa chung với
    # ``scan_tool`` và gương của ConnectStore, nên một lần quét dài hay
    # một request khác không ghi đè mất thay đổi của nhau (F-E1).

    def get_tool(collection: str, tool_id: str) -> tuple[dict, dict]:
        registry = load()
        tool = engine.find_tool(registry, collection, tool_id)
        if tool is None:
            raise HTTPException(404, f"không có tool {tool_id}")
        return registry, tool

    def public_list(collection: str) -> list[dict]:
        return [engine.public_tool(t, ctx.state_dir) for t in load().get(collection, [])]

    # ---------------------------------------------------------------- inventory
    @router.get("/inventory")
    async def inventory(request: Request):
        auth(request)
        registry = load()
        platforms = []
        for entry in PLATFORM_CATALOGUE:
            item = dict(entry)
            stored = next((p for p in registry.get("platforms", [])
                           if isinstance(p, dict) and p.get("id") == entry["id"]), None)
            if stored:
                item.update({k: v for k, v in stored.items() if k != "id"})
            item["status"] = item.get("status") or _platform_status(ctx, entry["id"])
            platforms.append(item)
        # Platform tự thêm (router mở rộng ghi qua ConnectStore, gương giữ
        # trong tools.json): gộp vào inventory để FE khỏi phải gộp hai nguồn.
        # Không bao giờ lộ key: mục registry không có has_api_key/api_key.
        catalogue_ids = {e["id"] for e in PLATFORM_CATALOGUE}
        for stored in registry.get("platforms", []):
            if not isinstance(stored, dict) or stored.get("id") in catalogue_ids:
                continue
            item = dict(stored)
            item["status"] = item.get("status") or "not_configured"
            platforms.append(item)
        return {"mcp": public_list("mcp"), "skills": public_list("skills"),
                "platforms": platforms}

    @router.get("/platforms")
    async def platforms(request: Request):
        return (await inventory(request))["platforms"]

    # ---------------------------------------------------------------- add
    @router.post("/mcp")
    async def add_mcp(body: McpCreateIn, request: Request):
        session = auth(request)
        name, kind, config = body.name.strip(), body.kind, dict(body.config)
        if not name:
            raise HTTPException(400, "cần tên cho MCP")
        if kind in ("package", "remote"):
            # Chuẩn hóa path lạc: ``path`` chỉ có nghĩa với MCP
            # local/source (thư mục mã nguồn trên server để quét);
            # package/remote không quét path nên path gửi kèm (form có
            # thể gửi path cũ khi đổi kind) bị bỏ qua thay vì lưu rác
            # đường dẫn hệ thống và lọt vào fingerprint gây quét lại oan.
            config.pop("path", None)
        if kind in ("local", "source"):
            command = config.get("command")
            if (not isinstance(command, list) or not command
                    or not all(isinstance(p, str) and p for p in command)):
                raise HTTPException(400, "MCP local cần config.command là danh sách lệnh")
            # F2: path mã nguồn trên server là tùy chọn (không khai thì quét
            # fail source-missing), nhưng đã khai thì phải là thư mục thật,
            # không phải thư mục hệ thống, và được lưu dạng tuyệt đối —
            # cùng luật với form skill ở dưới. Chuỗi rỗng = không khai.
            _clean_mcp_source_path(config, ctx.state_dir)
        elif kind == "package":
            ecosystem = config.get("ecosystem", "npm")
            if isinstance(ecosystem, str):
                ecosystem = ecosystem.strip().lower()
            # Store the normalized ecosystem explicitly (npm|pypi) so a
            # PyPI (uvx) item reads back as PyPI instead of depending on
            # the "npm" default at every later read.
            config["ecosystem"] = ecosystem
            # The UI form never asks for a registry (limit 2: official only) —
            # a missing one defaults to the official registry of the ecosystem
            # instead of failing. An explicitly different registry still fails
            # in validate_package_spec below.
            registry = config.get("registry") or (
                engine.OFFICIAL_NPM_REGISTRY if ecosystem == "npm"
                else engine.OFFICIAL_PYPI_REGISTRY)
            config["registry"] = registry
            engine.validate_package_spec(ecosystem,
                                         config.get("package", ""), config.get("version", ""),
                                         registry)
        elif kind == "remote":
            config["url"] = _require_https_url(config.get("url", ""))
        else:
            raise HTTPException(400, f"kind MCP không hỗ trợ: {kind!r}")
        # Secret-named config keys are never stored in plain config (the
        # token lives in its sealed file); strip them at the door.
        config = engine.strip_secret_keys(config)
        tool_id = engine.new_tool_id()
        tool = {"id": tool_id, "kind": kind, "name": name, "enabled": False,
                "config": config, "lock": None, "last_scan": None}
        if body.auth_secret and not body.auth_secret.strip():
            raise HTTPException(
                400, "auth_secret trống — bỏ trống hẳn hoặc nhập token thật")
        if body.auth_secret:
            if kind != "remote":
                raise HTTPException(400, "auth_secret chỉ dùng cho remote MCP")
            write_secret(engine.secret_path(ctx.state_dir, tool_id), body.auth_secret,
                         sealer=ctx.sealer)
            tool["has_auth"] = True
        engine.update_registry(ctx.state_dir,
                               lambda registry: registry["mcp"].append(tool))
        audit(session, "connect.mcp.create", tool_id, {"kind": kind, "name": name})
        return engine.public_tool(tool, ctx.state_dir)

    @router.post("/skills")
    async def add_skill(body: SkillCreateIn, request: Request):
        session = auth(request)
        name = body.name.strip()
        if not name:
            raise HTTPException(400, "cần tên cho skill")
        path = _clean_skill_source_path(body.path, ctx.state_dir)
        tool = {"id": engine.new_tool_id(), "kind": "skill", "name": name, "enabled": False,
                "config": {"path": path,
                           # Default: the evaluated pair gate (skillshield+argus).
                           # An explicit scanner stays explicit (tests use an unknown
                           # name to exercise the fail-closed path).
                           "scanner": body.scanner or engine.DEFAULT_SKILL_SCANNER},
                "lock": None,
                "last_scan": None}
        engine.update_registry(ctx.state_dir,
                               lambda registry: registry["skills"].append(tool))
        audit(session, "connect.skill.create", tool["id"], {"name": name})
        return engine.public_tool(tool, ctx.state_dir)

    # ---------------------------------------------------------------- scan / test / enable / delete
    # One implementation serves both families; the frontend uses the same flow for
    # MCP and skills (add -> scan -> report -> enable).

    def _scan_routes(collection: str) -> None:
        singular = "mcp" if collection == "mcp" else "skill"

        @router.post(f"/{collection}/{{tool_id}}/scan")
        async def scan(tool_id: str, request: Request):
            session = auth(request)
            _registry, _tool = get_tool(collection, tool_id)
            report = await asyncio.to_thread(engine.scan_tool, ctx.state_dir, tool_id,
                                             collection=collection)
            audit(session, f"connect.{singular}.scan", tool_id,
                  {"verdict": report.verdict})
            return report.to_dict()

        @router.get(f"/{collection}/{{tool_id}}/scan")
        async def latest(tool_id: str, request: Request):
            auth(request)
            report = engine.latest_scan(ctx.state_dir, tool_id, collection=collection)
            if report is None:
                raise HTTPException(404, "tool này chưa quét lần nào")
            return report

        @router.post(f"/{collection}/{{tool_id}}/test")
        async def test(tool_id: str, request: Request):
            session = auth(request)
            _registry, tool = get_tool(collection, tool_id)
            try:
                tools = await asyncio.to_thread(_probe_tools, ctx, tool)
            except engine.ConnectError as exc:
                # McpClientError là con của ConnectError; probe package còn
                # hỏng ở tầng metadata/tải gói (ConnectError, vd mạng/
                # registry không tới được) — trả ok:false có lý do thay vì
                # để lỗi thoát thành 500 trần.
                audit(session, f"connect.{singular}.test", tool_id, {"ok": False})
                return {"ok": False, "error": str(exc)}
            audit(session, f"connect.{singular}.test", tool_id, {"ok": True})
            return {"ok": True, "tools": [t["name"] for t in tools]}

        @router.post(f"/{collection}/{{tool_id}}/enable")
        async def enable(tool_id: str, request: Request):
            session = auth(request)
            _registry, tool = get_tool(collection, tool_id)
            # Cổng Bật chạy trên ảnh chụp (kiểm lock package có thể chạm
            # mạng nên chạy ở thread riêng, không giữ khóa registry).
            # Trước khi ghi, chu trình có khóa nạp lại mục tươi và kiểm
            # lại các dấu rẻ: mục bị sửa/quét lại/xóa trong lúc kiểm thì
            # từ chối thay vì bật trên mã chưa được kiểm.
            checked_fingerprint = engine.config_fingerprint(tool)
            checked_lock = tool.get("lock")
            ok, reason = await asyncio.to_thread(
                engine.can_enable, tool, state_dir=ctx.state_dir)
            if not ok:
                raise HTTPException(400, f"không bật được: {reason}")

            def apply_enable(registry: dict) -> dict:
                current = engine.find_tool(registry, collection, tool_id)
                if current is None:
                    raise HTTPException(404, f"không có tool {tool_id}")
                last = current.get("last_scan")
                if (engine.config_fingerprint(current) != checked_fingerprint
                        or current.get("lock") != checked_lock
                        or not isinstance(last, dict) or last.get("verdict") != "pass"
                        or engine.code_hash_stale(current, ctx.state_dir)):
                    raise HTTPException(
                        400, "không bật được: mã đã đổi sau lần quét gần nhất "
                             "(lệnh chạy/địa chỉ/phiên bản/mã nguồn) — quét lại rồi mới bật")
                current["enabled"] = True
                return engine.public_tool(current, ctx.state_dir)

            enabled_tool = engine.update_registry(ctx.state_dir, apply_enable)
            audit(session, f"connect.{singular}.enable", tool_id, {})
            return enabled_tool

        @router.post(f"/{collection}/{{tool_id}}/disable")
        async def disable(tool_id: str, request: Request):
            session = auth(request)
            get_tool(collection, tool_id)

            def apply_disable(registry: dict) -> dict:
                current = engine.find_tool(registry, collection, tool_id)
                if current is None:
                    raise HTTPException(404, f"không có tool {tool_id}")
                current["enabled"] = False
                return engine.public_tool(current, ctx.state_dir)

            disabled_tool = engine.update_registry(ctx.state_dir, apply_disable)
            audit(session, f"connect.{singular}.disable", tool_id, {})
            return disabled_tool

        @router.delete(f"/{collection}/{{tool_id}}")
        async def delete(tool_id: str, request: Request):
            session = auth(request)
            get_tool(collection, tool_id)
            # Xóa row store TRƯỚC, rồi xóa mục registry, cả hai trong cùng
            # khóa registry mà ``sync_to_registry`` cầm khi ghi gương:
            # gương không thể chen vào giữa hai bước để hồi sinh mục vừa
            # xóa từ row store còn sót (thứ tự cũ xóa registry trước mở
            # đúng cửa sổ đó).
            with engine.registry_lock(ctx.state_dir):
                # Đồng bộ store (best-effort, không phá route xóa cũ):
                # router mở rộng ghi gương từ store, nên row store còn
                # sót sẽ hồi sinh mục vừa xóa ở lần ghi gương sau. Lỗi ở
                # đây không chặn response xóa.
                try:
                    from .connect_store import ConnectStore

                    _store = ConnectStore(ctx.state_dir)
                    try:
                        if collection == "mcp":
                            _store.delete_mcp(tool_id)
                        else:
                            _store.delete_skill(tool_id)
                    finally:
                        _store.close()
                except Exception:
                    pass

                def apply_delete(registry: dict) -> None:
                    if engine.find_tool(registry, collection, tool_id) is None:
                        raise HTTPException(404, f"không có tool {tool_id}")
                    registry[collection] = [
                        t for t in registry[collection]
                        if not (isinstance(t, dict) and t.get("id") == tool_id)]

                engine.update_registry(ctx.state_dir, apply_delete)
            secret = engine.secret_path(ctx.state_dir, tool_id)
            try:
                secret.unlink()
            except OSError:
                pass
            audit(session, f"connect.{singular}.delete", tool_id, {})
            return {"deleted": tool_id}

    _scan_routes("mcp")
    _scan_routes("skills")
    return router


def _platform_status(ctx, platform_id: str) -> str:
    if platform_id == "github":
        secrets = ctx.state_dir / "secrets"
        return ("configured" if secrets.is_dir() and
                any(p.name.startswith("github_pat_") for p in secrets.iterdir())
                else "not_configured")
    if platform_id == "ntfy":
        try:
            return "configured" if ctx.config().notify.ntfy else "not_configured"
        except Exception:
            return "not_configured"
    return "not_configured"


def _probe_tools(ctx, tool: dict) -> list[dict]:
    """The connection check: local/source over stdio, remote over HTTP, package
    inside the scan container (download verified first, offline, scripts off)."""
    raw_config = tool.get("config", {})
    config = raw_config if isinstance(raw_config, dict) else {}
    kind = tool.get("kind")
    if kind in ("local", "source"):
        command = config.get("command")
        if (not isinstance(command, list) or not command
                or not all(isinstance(p, str) and p for p in command)):
            raise engine.McpClientError(
                "MCP local không khai config.command là danh sách lệnh hợp lệ")
        return engine.list_tools_stdio(list(command))
    if kind == "remote":
        url = config.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise engine.McpClientError("remote MCP phải dùng https://")
        headers = {}
        secret_file = engine.secret_path(ctx.state_dir, tool["id"])
        if secret_file.exists():
            try:
                token = read_secret(secret_file, sealer=ctx.sealer)
            except Exception as exc:
                # A corrupt sealed token is a probe failure the owner can
                # fix by re-entering it — ok:false, never a 500.
                raise engine.McpClientError(
                    "không đọc được token remote đã niêm phong — nhập lại auth_secret") from exc
            headers["Authorization"] = "Bearer " + token
        return engine.list_tools_remote(url, headers)
    if kind == "package":
        return _probe_package_tools(ctx, tool, config)
    if kind == "skill":
        raise engine.McpClientError("skill không có tools/list — dùng scan thay cho test")
    raise engine.McpClientError(f"kind không hỗ trợ: {kind!r}")


def _probe_package_tools(ctx, tool: dict, config: dict) -> list[dict]:
    from ..sandbox import SandboxSettings

    ecosystem = config.get("ecosystem", "npm")
    name, version = config.get("package", ""), config.get("version", "")
    engine.validate_package_spec(
        ecosystem, name, version,
        config.get("registry") or (engine.OFFICIAL_NPM_REGISTRY if ecosystem == "npm"
                                   else engine.OFFICIAL_PYPI_REGISTRY))
    if ecosystem == "npm":
        meta = engine.npm_package_metadata(name, version)
        data = engine.download_package_file(meta["tarball_url"],
                                            expected_sha512=meta["integrity_sha512"])
        filename = "package.tgz"
    else:
        meta = engine.pypi_package_metadata(name, version)
        data = engine.download_package_file(meta["file_url"],
                                            expected_sha256=meta["integrity_sha256"])
        filename = ("package.whl" if meta.get("packagetype") == "bdist_wheel"
                    else "package.tar.gz")
    import tempfile

    server_command = engine.package_runtime_command(config)
    with tempfile.TemporaryDirectory(prefix="kite-pkg-") as pkg_dir:
        (Path(pkg_dir) / filename).write_bytes(data)
        return engine.list_tools_in_container(
            SandboxSettings(), pkg_dir=Path(pkg_dir), pkg_filename=filename,
            ecosystem=ecosystem, server_command=server_command)
