"""Connect — the security gate for owner-added MCP servers, skills and platforms (Gói 5).

Every tool the owner adds goes ``add -> scan -> owner reads the report -> enable``; nothing
is enabled without a passing scan, and a package is never enabled without a matching lock.
The five package limits from the plan are enforced in code, not in prose:

1. Never install/run a package on the host. Downloads are plain HTTPS GETs on the host
   (data only, nothing executes) and every install/list step runs in a throw-away scan
   container (``--rm``, ``network=none``, no workspace/secret mount, ``--ignore-scripts``).
2. Only the official registries (``registry.npmjs.org`` / ``pypi.org``), an exactly pinned
   version (no ``latest``, no ``^``/``~``/ranges) and a sha512 integrity recorded in the
   lock and re-checked on every use (enable, and scan).
3. Quarantine: a version published less than 7 days ago scans as ``wait``, never ``pass``.
4. The whole dependency tree is scanned through OSV.dev ``querybatch``; one bad dep fails
   the whole package.
5. At real run time an MCP package still runs natively on the EC2 host with the owner's
   rights — the API answers carry that warning (``runtime_warning``) so the UI shows it,
   and enable is the owner's explicit acceptance of that residual risk.

A scan stamps the exact code it covered (``scan_fingerprint``: a hash of the scanned
config — command, source path, URL, package + version, server command, skill scanner —
plus ``code_hash`` in the report: a hash of the source tree's contents for
local/source/skill tools). ``can_enable`` refuses when either stamp no longer matches
the current tool, so editing a tool — or editing/deleting its source files after a
passing scan — always forces a rescan; entries scanned before these stamps existed
keep the old behaviour instead of breaking. System directories (roots and their
subdirectories, symlink-resolved) are never source: the API door, the scan engine
and the store all enforce the one law in ``system_source_path``, so a hand-edited
registry gets no weaker treatment than an API request.

Network decision for the package download step (Gói 5, option (b)): the tarball is fetched
on the host with a plain HTTPS GET, hash-checked, then copied into the scan container,
which stays offline. The container never touches the Internet (law D3: setup is offline
by default) and the host never executes package code. Option (a) — a bridged scan
container with full Internet — was rejected for that reason.

MCPiranha is the scanner for MCP servers with source code (v0.4.1, verified live 25/11:
``mcpiranha scan <dir> --format json`` reports ``findings`` with ``rule_id``/``severity``/
``location``; a sample that collected ``os.environ`` keys hit ``MCP-SRC-002`` high, while
a sample that exfiltrated a file through ``subprocess`` + ``curl`` scored zero findings —
the AST scan alone does not see generic exfiltration, which is why tools/list in the
container and the OSV sweep exist alongside it). MCPiranha is deliberately NOT a
``pyproject.toml`` dependency: 0.4.1 requires ``mcp>=2.3`` and Kite pins ``mcp<2``
(pip's resolver reports the conflict); it runs as an external binary, and a missing
binary fails the scan closed instead of silently passing.

The skill scanner is a plug-in adapter (:class:`SkillScanner`): the evaluated pair
gate is ``skillshield`` 1.3.0 + Argus 0.2.1 (registered at import, see below);
an unknown scanner name fails closed with :class:`ScannerMissingError`.
Docker is not installed on this VM, so the scan container is built (reusing
``docker_run_args``) and unit-tested with a mocked docker call; a live container
run still needs Docker (CI/EC2).
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
from dataclasses import dataclass, field
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Protocol
import urllib.error
import urllib.parse
import urllib.request

MCPIRANHA_VERSION = "0.4.1"
QUARANTINE_DAYS = 7
QUARANTINE_SECONDS = QUARANTINE_DAYS * 86400
OFFICIAL_NPM_REGISTRY = "https://registry.npmjs.org"
OFFICIAL_PYPI_REGISTRY = "https://pypi.org"
PYPI_FILES_HOST = "files.pythonhosted.org"
# Skill scanners chosen by worker (a2)'s evaluation (25/11, 4 candidates x 4 samples):
# skillshield 1.3.0 is the main gate (4/4); Argus 0.2.1 is the mandatory companion
# (the only candidate that catches plain-language exfiltration, which skillshield
# misses). A skill is enabled only when BOTH are clean. Neither alone suffices.
SKILLSHIELD_VERSION = "1.3.0"
ARGUS_VERSION = "0.2.1"
ARGUS_PACKAGE = "@kurtfrancisco/argus"
DEFAULT_SKILL_SCANNER = "skillshield+argus"
OSV_QUERYBATCH_URL = "https://api.osv.dev/v1/querybatch"
MAX_DEP_NODES = 100
MAX_TARBALL_BYTES = 50 * 1024 * 1024
# Caps for one stdio tools/list session: a single JSON-RPC line and the
# total stdout read before the answer. A real tools/list answer is far
# below both; exceeding either fails the scan closed instead of letting
# a flooding server exhaust the host's memory.
MAX_STDIO_LINE_BYTES = 4 * 1024 * 1024
MAX_STDIO_TOTAL_BYTES = 64 * 1024 * 1024
FAIL_SEVERITIES = {"critical", "high"}
# Tool-poisoning findings fail the scan at any severity: a poisoned description is the
# headline MCP threat, and a "medium" poisoned prompt is still a poisoned prompt.
FAIL_RULE_PREFIXES = ("MCP-TP-",)
RUNTIME_WARNING = ("chủ duyệt = chấp nhận mã này chạy với quyền owner trên EC2; "
                   "quét lại + kiểm lock mỗi lần đổi version; có nút bật/tắt + gỡ")

CONNECT_DIRNAME = "connect"
REGISTRY_FILENAME = "tools.json"
SCANS_DIRNAME = "scans"


class ConnectError(ValueError):
    """A Connect operation cannot proceed (bad input, failed scan step, bad lock)."""


class ScannerMissingError(ConnectError):
    """The scanner a scan needs is not installed or not selected yet."""


class McpClientError(ConnectError):
    """The MCP server did not answer tools/list, or answered something unusable."""


class PackageHashMismatchError(ConnectError):
    """Downloaded package bytes do not match the registry integrity hash.

    A subclass so the package scan can tell a real hash mismatch (possible
    rug-pull, ``lock-hash-mismatch``) apart from a fetch/network failure
    (``package-error``) without matching on message text."""


# --------------------------------------------------------------------- reports

@dataclass
class Finding:
    rule: str
    severity: str            # critical | high | medium | low
    message: str
    scanner: str = ""
    location: str = ""

    def to_dict(self) -> dict:
        out = {"rule": self.rule, "severity": self.severity, "message": self.message}
        if self.scanner:
            out["scanner"] = self.scanner
        if self.location:
            out["location"] = self.location
        return out

    @classmethod
    def from_dict(cls, raw: dict) -> "Finding":
        return cls(rule=str(raw.get("rule", "")), severity=str(raw.get("severity", "medium")),
                   message=str(raw.get("message", "")), scanner=str(raw.get("scanner", "")),
                   location=str(raw.get("location", "")))


@dataclass
class ScanReport:
    verdict: str             # pass | fail | wait
    findings: list[Finding] = field(default_factory=list)
    scanner: str = ""
    scanner_version: str = ""
    scanned_at: str = ""
    tools: list[str] = field(default_factory=list)   # tool names tools/list actually saw
    # True only when tools/list actually answered (even with zero tools).
    # scan_tool replaces the card's tool list only then: a failed listing
    # (server down, container probe broken) must not zero the card to
    # "0 tool" for a server that did not change. Scan-time signal only —
    # deliberately not serialized in to_dict.
    tools_listed: bool = False
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        out: dict = {"verdict": self.verdict,
                     "findings": [f.to_dict() for f in self.findings],
                     "scanner": self.scanner, "scanner_version": self.scanner_version,
                     "scanned_at": self.scanned_at}
        if self.tools:
            out["tools"] = list(self.tools)
        out.update(self.extra)
        return out

    @classmethod
    def from_dict(cls, raw: dict) -> "ScanReport":
        raw = raw if isinstance(raw, dict) else {}
        raw_findings = raw.get("findings", [])
        raw_tools = raw.get("tools", [])
        return cls(verdict=str(raw.get("verdict", "fail")),
                   findings=[Finding.from_dict(f) for f in raw_findings
                             if isinstance(f, dict)] if isinstance(raw_findings, list) else [],
                   scanner=str(raw.get("scanner", "")),
                   scanner_version=str(raw.get("scanner_version", "")),
                   scanned_at=str(raw.get("scanned_at", "")),
                   tools=[str(t) for t in raw_tools] if isinstance(raw_tools, list) else [],
                   extra={k: v for k, v in raw.items()
                          if k not in ("verdict", "findings", "scanner", "scanner_version",
                                       "scanned_at", "tools")})


def utcnow_iso(now: float | None = None) -> str:
    moment = datetime.fromtimestamp(now if now is not None else time.time(), tz=timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def decide_verdict(findings: list[Finding], *, quarantined: bool = False) -> str:
    """fail beats wait beats pass. Any high/critical finding fails, as does any
    tool-poisoning finding at any severity."""
    for finding in findings:
        if finding.severity in FAIL_SEVERITIES or finding.rule.startswith(FAIL_RULE_PREFIXES):
            return "fail"
    return "wait" if quarantined else "pass"


def make_report(verdict: str, findings: list[Finding], scanner: str, scanner_version: str,
                *, scanned_at: str | None = None, tools: list[str] | None = None,
                tools_listed: bool = False,
                extra: dict | None = None) -> ScanReport:
    return ScanReport(verdict=verdict, findings=list(findings), scanner=scanner,
                      scanner_version=scanner_version,
                      scanned_at=scanned_at or utcnow_iso(), tools=list(tools or []),
                      tools_listed=tools_listed,
                      extra=dict(extra or {}))


# --------------------------------------------------------------------- registry

def connect_dir(state_dir: Path) -> Path:
    return Path(state_dir) / CONNECT_DIRNAME


def registry_path(state_dir: Path) -> Path:
    return connect_dir(state_dir) / REGISTRY_FILENAME


def scans_dir(state_dir: Path) -> Path:
    return connect_dir(state_dir) / SCANS_DIRNAME


def secret_path(state_dir: Path, tool_id: str) -> Path:
    """Where a remote MCP's Authorization token lives (sealed; same convention as the
    per-environment GitHub PATs: ``state_dir/secrets/...``)."""
    return Path(state_dir) / "secrets" / f"connect_mcp_{tool_id}"


# One lock per registry file, shared by every writer in this process (the
# scan engine, both web routers, the Connect store mirror). A registry
# update is a read-modify-write cycle: without one lock around the whole
# cycle, two writers interleave load/save and the later save silently
# drops the earlier writer's change (lost update — a card created during
# a slow scan vanished when the scan saved its stale snapshot). The lock
# is re-entrant so helpers may nest (``update_registry`` -> ``save_registry``).
_REGISTRY_LOCKS: dict[str, threading.RLock] = {}
_REGISTRY_LOCKS_GUARD = threading.Lock()


def registry_lock(state_dir: Path) -> threading.RLock:
    """The process-wide lock guarding one state's registry read-modify-write
    cycles. Every path that loads the registry, changes it and saves it
    back holds this lock for the whole cycle — see :func:`update_registry`.
    Long work (a scan) never holds it: it snapshots, works unlocked, then
    re-loads and merges under the lock."""
    key = str(registry_path(state_dir).resolve())
    with _REGISTRY_LOCKS_GUARD:
        lock = _REGISTRY_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _REGISTRY_LOCKS[key] = lock
        return lock


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write ``data`` as JSON atomically and safe under concurrency: the
    temp file is unique per writer (pid + random suffix, same directory),
    so two writers never truncate or replace each other's temp file —
    the old fixed ``<name>.tmp`` made concurrent saves fail with
    ``FileNotFoundError`` (one writer replaced the shared temp first)
    or publish a half-written file. ``os.replace`` then swaps the
    finished temp over the target in one step; a reader always sees a
    whole old or whole new file."""
    if path.parent.is_symlink():
        raise OSError(f"{path.parent} is a symlink; refusing to write the registry through it")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, temp_name = tempfile.mkstemp(dir=path.parent,
                                     prefix=f".{path.name}.{os.getpid()}.",
                                     suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def empty_registry() -> dict:
    return {"mcp": [], "skills": [], "platforms": []}


def load_registry(state_dir: Path) -> dict:
    """The owner's Connect registry. A corrupt file fails closed (never silently reset:
    silently dropping the registry would silently drop every scan verdict).
    The read holds the registry lock briefly so an in-process reader never
    observes a writer mid-cycle; the file swap itself is atomic
    (:func:`_atomic_write_json`), so the snapshot is always whole."""
    with registry_lock(state_dir):
        return _load_registry_locked(state_dir)


def _load_registry_locked(state_dir: Path) -> dict:
    path = registry_path(state_dir)
    if not path.exists():
        return empty_registry()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConnectError(f"không đọc được registry Connect: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConnectError("registry Connect không phải object JSON")
    registry = empty_registry()
    for key in registry:
        items = raw.get(key, [])
        if not isinstance(items, list):
            raise ConnectError(f"registry Connect: mục {key!r} không phải danh sách")
        registry[key] = items
    return registry


def save_registry(state_dir: Path, registry: dict) -> None:
    """Persist a whole registry snapshot. The write itself is serialized
    and atomic, but a bare load-then-save still loses concurrent changes:
    writers that modify the registry go through :func:`update_registry`
    (or hold :func:`registry_lock` across load-modify-save) instead."""
    with registry_lock(state_dir):
        _atomic_write_json(registry_path(state_dir), registry)


def update_registry(state_dir: Path, mutator: Callable[[dict], object]):
    """One locked registry read-modify-write cycle: load fresh, let
    ``mutator`` change the registry dict in place, save, and return the
    mutator's result. The lock covers the whole cycle, so concurrent
    writers serialize instead of overwriting each other's snapshot.
    A mutator that raises saves nothing — the registry on disk is
    untouched — which is how the web routes turn a missing tool into a
    404 without a partial write."""
    with registry_lock(state_dir):
        registry = _load_registry_locked(state_dir)
        result = mutator(registry)
        _atomic_write_json(registry_path(state_dir), registry)
        return result


def new_tool_id() -> str:
    return "tool-" + os.urandom(6).hex()


def find_tool(registry: dict, collection: str, tool_id: str) -> dict | None:
    for tool in registry.get(collection, []):
        if isinstance(tool, dict) and tool.get("id") == tool_id:
            return tool
    return None


def _tool_config_problem(tool: dict, state_dir: Path | None = None) -> str:
    """Why a tool's stored config cannot run as declared ("" when it can):
    a non-dict config, a wrong-typed/missing command, a system source
    path, an invalid package spec, a non-https remote URL, an unknown
    kind. Shared by the display status and the enable gate so a broken
    item reads disabled AND refuses to enable. A tool with no ``config``
    key at all is a legacy entry and keeps the old behaviour."""
    if not isinstance(tool, dict):
        return "mục registry không đúng dạng — sửa lại mục rồi quét lại"
    if "config" not in tool:
        return ""
    config = tool.get("config")
    if not isinstance(config, dict):
        return "config của mục không đúng dạng — sửa lại config rồi quét lại"
    kind = tool.get("kind")
    if kind in ("local", "source"):
        command = config.get("command")
        if (not isinstance(command, list) or not command
                or not all(isinstance(p, str) and p for p in command)):
            return "config.command không phải danh sách lệnh hợp lệ — sửa lại rồi quét lại"
        path = config.get("path")
        if path is not None and not isinstance(path, str):
            return "config.path không phải chuỗi đường dẫn — sửa lại rồi quét lại"
        if isinstance(path, str) and path.strip() and system_source_path(path, state_dir):
            return "đường dẫn mã nguồn là thư mục hệ thống — khai thư mục chứa mã nguồn rồi quét lại"
        return ""
    if kind == "package":
        try:
            validate_package_spec(
                config.get("ecosystem", "npm"), config.get("package", ""),
                config.get("version", ""),
                config.get("registry") or (
                    OFFICIAL_NPM_REGISTRY if config.get("ecosystem", "npm") == "npm"
                    else OFFICIAL_PYPI_REGISTRY))
        except ConnectError as exc:
            return f"spec package không hợp lệ: {exc} — sửa lại rồi quét lại"
        return ""
    if kind == "remote":
        url = config.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            return "remote MCP phải dùng https:// — sửa lại địa chỉ rồi quét lại"
        return ""
    if kind == "skill":
        path = config.get("path")
        if not isinstance(path, str) or not path.strip():
            return "skill không có path hợp lệ — sửa lại rồi quét lại"
        if system_source_path(path, state_dir):
            return "path skill là thư mục hệ thống — khai thư mục chứa skill rồi quét lại"
        return ""
    if kind == "platform":
        return ""
    return f"kind không hỗ trợ: {kind!r} — sửa lại loại mục rồi quét lại"


def tool_status(tool: dict, state_dir: Path | None = None) -> str:
    """The display status the web contract promises per inventory item
    (HOP-DONG-GIAO-TIEP.md §Connect): enabled / disabled / pending_scan /
    pending_approval. Derived from the stored fields only — no network, no scan
    (the enable gate in ``can_enable`` still re-checks the scan + package lock
    at the moment that matters).

    ``enabled`` is shown only while the enable gate's stored-field half
    still holds: the latest scan is ``pass`` AND the scanned code is
    unchanged (stamped fingerprint matches; for a tool flagged enabled,
    with ``state_dir`` the source-tree ``code_hash`` must not be stale
    either — that is the dangerous display, "Đã kết nối" on changed
    code, and enabled tools are few, so the tree hash stays off the
    inventory hot path for merely-pending items; their gate still
    re-checks the hash at enable time). A stored ``enabled`` flag whose
    scan turned warning, or whose code changed after the passing scan,
    therefore reads as ``disabled`` / ``pending_scan`` — never
    "Đã kết nối" on unscanned code. A legacy passing scan without a
    fingerprint stamp keeps the old behaviour (fingerprint-only gate)."""
    if _tool_config_problem(tool, state_dir):
        # A broken config (hand-edited, wrong-typed, system path) reads as
        # disabled — never "enabled" — until the owner repairs it.
        return "disabled"
    last = tool.get("last_scan")
    if not isinstance(last, dict) or not last:
        return "pending_scan"
    if last.get("verdict") != "pass":
        return "disabled"
    stamped = tool.get("scan_fingerprint")
    if stamped is not None and stamped != config_fingerprint(tool):
        return "pending_scan"
    if not tool.get("enabled"):
        return "pending_approval"
    if code_hash_stale(tool, state_dir):
        return "pending_scan"
    return "enabled"


_SECRET_KEY_NAMES = frozenset({
    "auth_secret", "token", "secret", "authorization", "api_key", "apikey",
    "x_api_key", "password", "passwd", "access_token", "refresh_token",
    "client_secret", "private_key", "cookie", "set_cookie", "bearer",
})
_SECRET_KEY_SUFFIXES = ("_token", "_secret", "_password", "_passwd", "_api_key")


def is_secret_key(key: object) -> bool:
    """A config key whose value must never be stored in plain config or shown."""
    name = str(key).strip().lower().replace("-", "_")
    return name in _SECRET_KEY_NAMES or name.endswith(_SECRET_KEY_SUFFIXES)


def strip_secret_keys(value):
    """Recursively drop secret-named keys from a config value.

    ``env`` mappings keep their entries verbatim: env var names are not
    config keys, and the runtime needs the values server-side (the public
    view drops ``env`` wholesale instead)."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if is_secret_key(key):
                continue
            out[key] = item if key == "env" and isinstance(item, dict) \
                else strip_secret_keys(item)
        return out
    if isinstance(value, list):
        return [strip_secret_keys(item) for item in value]
    return value


def strip_url_credentials(url):
    """A URL with any embedded userinfo removed (display-safe)."""
    if not isinstance(url, str) or "://" not in url:
        return url
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not (parts.username or parts.password):
        return url
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host + (f":{port}" if port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def public_tool(tool: dict, state_dir: Path | None = None) -> dict:
    """What the browser may see: never a secret value, only whether one is stored.

    The flat display fields are part of the web contract (HOP-DONG-GIAO-TIEP.md
    §Connect; the frontend's ``ConnectMcpItem``/``ConnectSkillItem`` types):
    the stored shape keeps everything nested under ``config`` but the cards
    read ``command``/``args``/``source``/``url``/``package_name``/``version``/
    ``path``/``status`` at the top level. Two fields are deliberately NOT
    flattened here: ``tools`` (listing them spawns the MCP server — the owner
    gets them from the on-demand test endpoint instead) and ``lock_mismatch``
    (checking it needs a live registry round-trip per package tool).

    Environment variables are secrets too (a value may itself be a token):
    they live in two stored homes — top-level ``env`` and ``config.env``
    (the add-MCP form writes the latter) — and NEITHER value ever leaves
    here. The browser only gets the sorted key names as ``env_keys`` (MCP
    only), so the edit modal can show "KEY=" with an empty value box and
    "empty = keep the old value". The stored values stay server-side
    (``tools.json`` mirror + ConnectStore), where the runtime reads them.
    """
    if not isinstance(tool, dict):
        # One malformed registry entry must not take the whole Connect page
        # down: it reads back as a broken, disabled placeholder the owner
        # can see (and delete/repair) instead of an HTTP 500.
        return {"id": "", "kind": "unknown", "name": "(mục hỏng)", "enabled": False,
                "config": {}, "lock": None, "last_scan": None, "env_keys": [],
                "has_auth": False, "source": None, "path": None, "url": None,
                "package_name": None, "version": None, "status": "disabled"}
    out = {k: v for k, v in tool.items() if not is_secret_key(k)}
    raw_config = tool.get("config", {})
    config = dict(raw_config) if isinstance(raw_config, dict) else {}
    legacy_auth = bool(config.get("auth_secret"))
    # Secret-named keys anywhere in the config (api_key, headers.Authorization,
    # nested token, ...) never leave; a stored URL never carries credentials.
    config = strip_secret_keys(config)
    if isinstance(config.get("url"), str):
        config["url"] = strip_url_credentials(config["url"])
    # Env values never leave: collect only the key names, from both homes.
    env_keys: set[str] = set()
    for home in (tool.get("env"), config.get("env")):
        if isinstance(home, dict):
            env_keys.update(str(k) for k in home)
    config.pop("env", None)
    out["config"] = config
    out.pop("env", None)
    if tool.get("kind") != "skill":
        out["env_keys"] = sorted(env_keys)
    out["has_auth"] = bool(legacy_auth or tool.get("has_auth"))
    if tool.get("kind") == "package":
        out["runtime_warning"] = RUNTIME_WARNING
    # Flat display fields (see docstring): the first command element is the
    # executable, the rest are its arguments.
    command = config.get("command")
    if isinstance(command, list) and command:
        out["command"] = str(command[0])
        out["args"] = [str(part) for part in command[1:]]
    out["source"] = config.get("path")
    out["path"] = config.get("path")
    out["url"] = config.get("url")
    out["package_name"] = config.get("package")
    out["version"] = config.get("version")
    out["status"] = tool_status(tool, state_dir)
    return out


# --------------------------------------------------------------------- system source dirs + code hash
#
# One law for every layer (API door, scan engine, store): a system directory
# is never MCP/skill source. The block covers the system roots AND their
# subdirectories (``/etc/ssl`` is as much system territory as ``/etc``),
# with ``/usr/local`` carved out as the conventional owner-installed tree.
# Broad container roots (``/``, ``/home``, ``/tmp``...) are blocked only
# exactly — scanning the whole container is meaningless, a named subdir
# under it is a real source tree. Symlinks and ``..`` are resolved before
# the comparison, so ``link -> /etc`` and ``/proc/self/root/etc`` cannot
# slip past. The API door (web/connect.py) raises 400 from this law, the
# scan engine turns it into a fail finding without ever calling the
# scanner on the path, and the store refuses to persist it — a hand-edited
# ``tools.json`` gets no weaker treatment than an API request.

_SYSTEM_PREFIX_ROOTS = ("/etc", "/proc", "/sys", "/dev", "/root", "/boot",
                        "/bin", "/sbin", "/lib", "/lib64", "/run",
                        "/var/lib", "/var/log", "/usr")
_SYSTEM_EXACT_DIRS = frozenset(Path(p) for p in
                               ("/", "/var", "/opt", "/home", "/srv",
                                "/tmp", "/mnt", "/media"))
_SYSTEM_ALLOWED_SUBTREES = ("/usr/local",)


def _is_system_dir(candidate: Path) -> bool:
    if candidate in _SYSTEM_EXACT_DIRS:
        return True
    for allowed in _SYSTEM_ALLOWED_SUBTREES:
        root = Path(allowed)
        if candidate == root or root in candidate.parents:
            return False
    for prefix in _SYSTEM_PREFIX_ROOTS:
        root = Path(prefix)
        if candidate == root or root in candidate.parents:
            return True
    try:
        home = Path.home()
    except (OSError, RuntimeError):
        home = None
    if home is not None:
        for sensitive in (home / ".ssh", home / ".gnupg"):
            if candidate == sensitive or sensitive in candidate.parents:
                return True
    return False


def source_candidate(path, state_dir: Path | None = None) -> Path:
    """The absolute, ``.``/``..``-normalised form of a declared source path:
    a relative path is anchored at the Kite state dir (where the config
    lives), never at the server process cwd. Symlinks are NOT resolved
    here — the stored form keeps the owner's spelling; resolution happens
    only for the system-dir comparison."""
    candidate = Path(path)
    if not candidate.is_absolute():
        base = Path(state_dir) if state_dir is not None else Path.cwd()
        candidate = base / candidate
    return Path(os.path.normpath(candidate))


def _is_kite_state_dir(resolved: Path, state_dir: Path | None) -> bool:
    """True when ``resolved`` is Kite's own state root, its connect root, or
    inside its ``secrets/`` subtree. None of those is MCP/skill source code:
    declaring one would point the scanner at sealed secrets and runtime
    state instead of the code that runs (and scanner evidence could echo
    secret file names back into a report). Subfolders the owner keeps under
    the state dir (relative source paths anchor there) and uploaded skills
    under ``connect/skills/<id>`` stay allowed."""
    if state_dir is None:
        return False
    try:
        state = source_candidate(state_dir, None).resolve()
    except (OSError, RuntimeError):
        return True
    if resolved in (state, state / CONNECT_DIRNAME):
        return True
    secrets = state / "secrets"
    return resolved == secrets or secrets in resolved.parents


def system_source_path(path, state_dir: Path | None = None) -> bool:
    """True when ``path`` names a system directory (or a subdirectory of
    one) after symlink/``..`` resolution — or one of Kite's own state
    directories (see :func:`_is_kite_state_dir`). Anything that cannot be
    read as a path at all counts as blocked — fail closed."""
    if not isinstance(path, (str, os.PathLike)):
        return True
    if isinstance(path, str) and not path.strip():
        return True
    try:
        candidate = source_candidate(path, state_dir)
    except (TypeError, ValueError):
        return True
    if _is_system_dir(candidate):
        return True
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return True
    return _is_system_dir(resolved) or _is_kite_state_dir(resolved, state_dir)


def compute_file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_config_hash(config) -> str:
    """SHA-256 of a config dict (canonical JSON): the code hash for a remote
    MCP, whose 'code' is its URL + parameters — there is no source tree."""
    text = json.dumps(config, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_dir_hash(path: Path, *, exclude: tuple[Path, ...] = ()) -> str:
    """SHA-256 over a source tree: sorted relative paths (dirs, files and
    symlink targets) + file bytes. Skips ``.git``, ``__pycache__`` and
    ``.venv`` (generated, not code) plus any ``exclude`` subtree (Kite's own
    runtime state when the declared source happens to contain it — state
    churn is not a code change). A changed, added or removed file changes
    the hash — that is the point: the scan must be redone. Raises
    ConnectError when the tree cannot be hashed (not a directory, unreadable
    entry) so callers can fail closed instead of comparing garbage."""
    root = Path(path)
    try:
        is_dir = root.is_dir()
    except (OSError, ValueError):
        is_dir = False
    if not is_dir:
        raise ConnectError(f"không phải thư mục để băm mã: {path}")
    try:
        root_resolved = root.resolve()
        excluded = tuple(Path(item).resolve() for item in exclude)
    except (OSError, RuntimeError) as exc:
        raise ConnectError(f"không băm được cây mã nguồn {path}: {exc}") from exc

    def _excluded(full: Path) -> bool:
        return any(full == item or item in full.parents for item in excluded)

    def _walk_error(exc: OSError) -> None:
        raise ConnectError(f"không đọc được cây mã nguồn {path}: {exc}") from exc

    digest = hashlib.sha256()
    skipped = {".git", "__pycache__", ".venv"}
    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False,
                                                onerror=_walk_error):
        dirnames.sort()
        filenames.sort()
        for dirname in list(dirnames):
            full = Path(dirpath) / dirname
            if dirname in skipped or _excluded(full):
                dirnames.remove(dirname)
                continue
            rel = str(full.relative_to(root_resolved))
            if full.is_symlink():
                # Never descend into a symlinked dir (loop risk); its target
                # spelling is part of the code identity.
                digest.update(f"symlink-dir\0{rel}\0{os.readlink(full)}\0".encode("utf-8"))
                dirnames.remove(dirname)
            else:
                digest.update(f"dir\0{rel}\0".encode("utf-8"))
        for filename in filenames:
            full = Path(dirpath) / filename
            if _excluded(full):
                continue
            rel = str(full.relative_to(root_resolved))
            try:
                file_hash = compute_file_hash(full)
            except OSError as exc:
                raise ConnectError(
                    f"không đọc được file mã nguồn {full}: {exc}") from exc
            digest.update(f"file\0{rel}\0{file_hash}\0".encode("utf-8"))
    return digest.hexdigest()


def _code_hash_sentinel(marker: str, candidate: Path) -> str:
    return hashlib.sha256(f"kite:code-hash:{marker}:{candidate}".encode("utf-8")).hexdigest()


def _code_hash_for_path(path: str, state_dir: Path | None = None) -> str:
    """The code hash of one declared source path, fail-closed: a missing,
    system or unreadable tree hashes to a marker sentinel that can never
    equal a real tree hash, so the enable gate closes until a rescan."""
    candidate = source_candidate(path, state_dir)
    if system_source_path(path, state_dir):
        return _code_hash_sentinel("system", candidate)
    exclude: tuple[Path, ...] = ()
    if state_dir is not None:
        state = source_candidate(state_dir, None)
        try:
            state_resolved = state.resolve()
            candidate_resolved = candidate.resolve()
        except (OSError, RuntimeError):
            state_resolved = candidate_resolved = None
        if (state_resolved is not None and candidate_resolved is not None
                and (candidate_resolved == state_resolved
                     or candidate_resolved in state_resolved.parents)):
            # The declared source contains Kite's own state: the connect
            # mirror/scans, sealed secrets and sqlite churn under it are
            # runtime state, not MCP code — exclude them or every registry
            # write would look like a code change.
            items = [state / "connect", state / "secrets"]
            items.extend(sorted(state.glob("*.sqlite3*")))
            exclude = tuple(items)
    try:
        return compute_dir_hash(candidate, exclude=exclude)
    except ConnectError:
        try:
            is_dir = candidate.is_dir()
        except (OSError, ValueError):
            is_dir = False
        return _code_hash_sentinel("unreadable" if is_dir else "missing", candidate)


def compute_code_hash(kind, config, *, lock: dict | None = None,
                      state_dir: Path | None = None) -> str:
    """The code hash recorded with a scan, per item kind. Local/source MCP
    and skills hash their source tree (a missing/system tree hashes to a
    sentinel, never to a passable value); a package hashes its lock
    integrity when one is stored (else its pinned name@version); a remote
    MCP hashes its config (URL + params)."""
    config = config if isinstance(config, dict) else {}
    if kind in ("local", "source", "skill"):
        path = config.get("path")
        if isinstance(path, str) and path.strip():
            return _code_hash_for_path(path, state_dir)
        return compute_config_hash(config)
    if kind == "package":
        lock_obj = lock if isinstance(lock, dict) else config.get("lock")
        lock_obj = lock_obj if isinstance(lock_obj, dict) else {}
        integrity = lock_obj.get("integrity_sha512") or lock_obj.get("integrity_sha256") or ""
        if isinstance(integrity, str) and integrity:
            # surrogatepass: a lock integrity carrying a lone surrogate
            # (crafted JSON) hashes to a non-matching value, never raises.
            return hashlib.sha256(f"lock:{integrity}".encode("utf-8", "surrogatepass")).hexdigest()
        return compute_config_hash({"package": config.get("package"),
                                    "version": config.get("version"),
                                    "ecosystem": config.get("ecosystem", "npm")})
    return compute_config_hash(config)


def tool_code_hash(tool: dict, state_dir: Path | None = None) -> str:
    """The current code hash of one registry tool (see compute_code_hash)."""
    if not isinstance(tool, dict):
        return compute_config_hash({})
    return compute_code_hash(tool.get("kind"), tool.get("config"),
                             lock=tool.get("lock"), state_dir=state_dir)


def code_hash_stale(tool: dict, state_dir: Path | None = None) -> bool:
    """True when a source-bearing tool's current code no longer matches the
    code hash its last scan stamped (content changed, or the source dir is
    gone/system/unreadable). Only a stamped hash can go stale: a legacy
    scan without one keeps the fingerprint-only behaviour instead of
    breaking, and non-source kinds are covered by their lock/fingerprint."""
    if not isinstance(tool, dict) or tool.get("kind") not in ("local", "source", "skill"):
        return False
    config = tool.get("config")
    path = config.get("path") if isinstance(config, dict) else None
    if not isinstance(path, str) or not path.strip():
        return False
    last = tool.get("last_scan")
    stored = last.get("code_hash") if isinstance(last, dict) else None
    if not isinstance(stored, str) or not stored:
        return False
    # Bytes, not str: a stored hash with non-ASCII characters (crafted
    # registry JSON) must read as "stale", not raise TypeError.
    return not hmac.compare_digest(stored.encode("utf-8", "surrogatepass"),
                                   tool_code_hash(tool, state_dir).encode("utf-8", "surrogatepass"))


# --------------------------------------------------------------------- package pins, quarantine, locks

_NPM_NAME = re.compile(r"^(?:@[a-z0-9\-~][a-z0-9\-._~]*/)?[a-z0-9\-~][a-z0-9\-._~]*$")
_PYPI_NAME = re.compile(r"^([A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9])$")
_EXACT_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


def validate_package_spec(ecosystem: str, name: str, version: str, registry: str) -> None:
    """Limit 2, first half: official registry + exactly pinned version. Anything else
    (``latest``, ``^``/``~``, ranges, URLs) is rejected before any network happens.
    Wrong-typed fields (a hand-edited registry or a malformed API body sending
    ``version=42``) are a ConnectError naming the field — never a TypeError
    escaping as HTTP 500."""
    if not isinstance(ecosystem, str) or ecosystem not in ("npm", "pypi"):
        raise ConnectError(f"ecosystem không hỗ trợ: {ecosystem!r} (chỉ npm, pypi)")
    if not isinstance(registry, str):
        raise ConnectError(f"registry phải là chuỗi địa chỉ registry: {registry!r}")
    if not isinstance(name, str):
        raise ConnectError(f"package phải là chuỗi tên gói: {name!r}")
    if not isinstance(version, str):
        raise ConnectError(f"version phải là chuỗi phiên bản ghim tuyệt đối: {version!r}")
    if ecosystem == "npm":
        if registry.rstrip("/") != OFFICIAL_NPM_REGISTRY:
            raise ConnectError(f"chỉ dùng registry chính thức {OFFICIAL_NPM_REGISTRY}")
        if not _NPM_NAME.match(name or ""):
            raise ConnectError(f"tên package npm không hợp lệ: {name!r}")
    elif ecosystem == "pypi":
        if registry.rstrip("/") != OFFICIAL_PYPI_REGISTRY:
            raise ConnectError(f"chỉ dùng registry chính thức {OFFICIAL_PYPI_REGISTRY}")
        if not _PYPI_NAME.match(name or ""):
            raise ConnectError(f"tên package PyPI không hợp lệ: {name!r}")
    if not _EXACT_VERSION.match(version or ""):
        raise ConnectError(
            f"version phải ghim tuyệt đối (vd 1.2.3), không dùng {version!r} "
            "(không latest, không ^/~, không dải)")


def quarantine_check(published_at: str | None, *, now: float | None = None) -> tuple[bool, str]:
    """Limit 3: a version published less than 7 days ago is ``wait``. Returns
    (quarantined, human-readable reason). An unknown publish date fails closed."""
    if not published_at:
        return True, "không biết ngày publish của version này nên phải chờ (quarantine)"
    try:
        published = parse_iso(published_at)
    except ValueError:
        return True, f"ngày publish không đọc được: {published_at!r}"
    now_dt = datetime.fromtimestamp(now if now is not None else time.time(), tz=timezone.utc)
    age = (now_dt - published).total_seconds()
    if age < QUARANTINE_SECONDS:
        days = age / 86400
        return True, (f"version publish cách đây {days:.1f} ngày (< {QUARANTINE_DAYS} ngày quarantine) — "
                      "chờ đủ 7 ngày rồi quét lại")
    return False, ""


def sha512_hex(data: bytes) -> str:
    return hashlib.sha512(data).hexdigest()


def normalize_integrity(integrity: str) -> str:
    """npm integrity is ``sha512-<base64>``; Kite's lock keeps hex. Both spellings compare.
    A non-string integrity (malformed metadata/lock) normalises to empty —
    it can never verify, which is the fail-closed answer."""
    text = integrity.strip() if isinstance(integrity, str) else ""
    if text.startswith("sha512-"):
        try:
            import base64
            return base64.b64decode(text[len("sha512-"):]).hex()
        except ValueError:
            return text
    return text.lower()


def verify_lock_integrity(lock: dict | None, expected_integrity: str) -> bool:
    """Limit 2, second half: the stored lock must match the registry's integrity, checked
    with a constant-time comparison. No lock, or no expected value, never verifies."""
    if not isinstance(lock, dict) or not lock or not expected_integrity:
        return False
    stored = normalize_integrity(str(lock.get("integrity_sha512", "")))
    expected = normalize_integrity(expected_integrity)
    return bool(stored and expected) and hmac.compare_digest(
        stored.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass"))


def verify_tarball_bytes(data: bytes, expected_sha512: str) -> bool:
    if not expected_sha512:
        return False
    return hmac.compare_digest(sha512_hex(data).encode("utf-8", "surrogatepass"),
                               normalize_integrity(expected_sha512).encode("utf-8", "surrogatepass"))


# --------------------------------------------------------------------- HTTP (host-side only, data only)

# Transport failures that escape urllib mid-flight instead of arriving as
# URLError: a truncated body (http.client.IncompleteRead), a peer that drops
# the connection (RemoteDisconnected / ConnectionResetError), TLS and socket
# errors (OSError; socket.timeout is TimeoutError). Every HTTP helper below
# folds these into ConnectError so a network hiccup becomes a saved
# ``package-error`` report, never a bare 500 with no trace.
TRANSPORT_ERRORS = (urllib.error.URLError, http.client.HTTPException,
                    ConnectionError, TimeoutError, OSError)


def _http_get_json(url: str, *, timeout: int = 30) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "Kite-connect/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            parsed = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ConnectError(f"GET {url} trả {exc.code}") from exc
    except TRANSPORT_ERRORS as exc:
        raise ConnectError(f"mạng/registry không tới được khi GET {url}: {exc}") from exc
    except ValueError as exc:
        raise ConnectError(f"GET {url} trả dữ liệu không đọc được: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConnectError(f"GET {url} trả dữ liệu không đọc được: JSON không phải object")
    return parsed


def _http_get_bytes(url: str, *, timeout: int = 60) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Kite-connect/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(MAX_TARBALL_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ConnectError(f"GET {url} trả {exc.code}") from exc
    except TRANSPORT_ERRORS as exc:
        raise ConnectError(f"mạng/registry không tới được khi GET {url}: {exc}") from exc
    if len(data) > MAX_TARBALL_BYTES:
        raise ConnectError(f"tarball {url} lớn hơn giới hạn {MAX_TARBALL_BYTES} bytes")
    return data


def _http_post_json(url: str, payload: dict, *, timeout: int = 30) -> dict:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body,
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "Kite-connect/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            parsed = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ConnectError(f"POST {url} trả {exc.code}") from exc
    except TRANSPORT_ERRORS as exc:
        raise ConnectError(f"mạng/registry không tới được khi POST {url}: {exc}") from exc
    except ValueError as exc:
        raise ConnectError(f"POST {url} trả dữ liệu không đọc được: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConnectError(f"POST {url} trả dữ liệu không đọc được: JSON không phải object")
    return parsed


def _check_tarball_host(url: str, allowed_hosts: tuple[str, ...]) -> None:
    if not isinstance(url, str) or not url:
        raise ConnectError(f"tarball URL không đúng dạng: {url!r}")
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError as exc:
        raise ConnectError(f"tarball URL không đọc được: {url!r}") from exc
    if host not in allowed_hosts:
        raise ConnectError(f"tarball host {host!r} không nằm trong registry chính thức "
                           f"(chỉ {', '.join(allowed_hosts)})")


# --------------------------------------------------------------------- registry metadata + dep tree

def npm_package_metadata(name: str, version: str, *,
                         registry_get: Callable[[str], dict] | None = None) -> dict:
    """``{tarball_url, integrity_sha512, published_at}`` for an exactly pinned npm
    version. The tarball URL must stay on the official registry host (limit 2: no
    arbitrary tarball URLs)."""
    get = registry_get or _http_get_json
    quoted = urllib.parse.quote(name, safe="@/")
    packument = get(f"{OFFICIAL_NPM_REGISTRY}/{quoted}")
    if not isinstance(packument, dict):
        raise ConnectError(f"metadata npm {name} không đúng dạng (không phải object JSON)")
    versions = packument.get("versions", {})
    if not isinstance(versions, dict):
        raise ConnectError(f"metadata npm {name} không đúng dạng (versions không phải object)")
    if version not in versions:
        raise ConnectError(f"npm {name}@{version} không có trên {OFFICIAL_NPM_REGISTRY}")
    entry = versions[version]
    if not isinstance(entry, dict):
        raise ConnectError(f"metadata npm {name}@{version} không đúng dạng (version không phải object)")
    dist = entry.get("dist", {})
    if not isinstance(dist, dict):
        raise ConnectError(f"metadata npm {name}@{version} không đúng dạng (dist không phải object)")
    tarball, integrity = dist.get("tarball", ""), dist.get("integrity", "")
    if not isinstance(tarball, str) or not tarball or not isinstance(integrity, str) or not integrity:
        raise ConnectError(f"npm {name}@{version} thiếu dist.tarball/integrity")
    _check_tarball_host(tarball, ("registry.npmjs.org",))
    time_map = packument.get("time", {})
    published = time_map.get(version) if isinstance(time_map, dict) else None
    dependencies = entry.get("dependencies", {}) or {}
    if not isinstance(dependencies, dict):
        raise ConnectError(f"metadata npm {name}@{version} không đúng dạng (dependencies không phải object)")
    return {"tarball_url": tarball, "integrity_sha512": integrity, "published_at": published,
            "dependencies": dict(dependencies)}


def pypi_package_metadata(name: str, version: str, *,
                          registry_get: Callable[[str], dict] | None = None) -> dict:
    """``{file_url, integrity_sha256, published_at}`` for a pinned PyPI version. PyPI
    publishes sha256 (not sha512); the lock stores the sha512 Kite computes from the
    same bytes after the sha256 check, so the lock still verifies on every use."""
    get = registry_get or _http_get_json
    quoted = urllib.parse.quote(name, safe="")
    doc = get(f"{OFFICIAL_PYPI_REGISTRY}/pypi/{quoted}/{urllib.parse.quote(version, safe='')}/json")
    if not isinstance(doc, dict):
        raise ConnectError(f"metadata PyPI {name} không đúng dạng (không phải object JSON)")
    urls = doc.get("urls", []) or []
    if not isinstance(urls, list):
        raise ConnectError(f"metadata PyPI {name}=={version} không đúng dạng (urls không phải danh sách)")
    file_entries = [u for u in urls if isinstance(u, dict)]
    if not file_entries:
        raise ConnectError(f"PyPI {name}=={version} không có file nào")
    # Prefer a wheel (installable without a build step, which would run code); fall back
    # to an sdist only to fail closed later in the container step.
    chosen = next((u for u in file_entries if u.get("packagetype") == "bdist_wheel"),
                  file_entries[0])
    digests = chosen.get("digests", {}) or {}
    if not isinstance(digests, dict):
        raise ConnectError(f"metadata PyPI {name}=={version} không đúng dạng (digests không phải object)")
    file_url, sha256 = chosen.get("url"), digests.get("sha256")
    if not isinstance(file_url, str) or not file_url or not isinstance(sha256, str) or not sha256:
        raise ConnectError(f"PyPI {name}=={version} thiếu url/digest sha256")
    _check_tarball_host(file_url, ("files.pythonhosted.org", "pypi.org"))
    info = doc.get("info", {}) or {}
    requires_dist = info.get("requires_dist") if isinstance(info, dict) else None
    return {"file_url": file_url, "integrity_sha256": sha256,
            "published_at": chosen.get("upload_time_iso_8601"),
            "packagetype": chosen.get("packagetype"),
            "requires_dist": list(requires_dist) if isinstance(requires_dist, list) else []}


def _parse_version_tuple(text: str) -> tuple[int, int, int] | None:
    if not isinstance(text, str):
        return None
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", text or "")
    if not match:
        return None
    return tuple(int(g) for g in match.groups())  # type: ignore[return-value]


def npm_resolve_range(versions: list[str], spec: str) -> str | None:
    """Resolve an npm range to the highest matching version (exact, ``^``, ``~``,
    ``>=``/``>``/``<=``/``<`` combos, ``1.x``/``*``). Anything unparsable — including
    ``latest`` and dist-tags — resolves to None so the caller fails closed."""
    if not isinstance(spec, str):
        return None
    spec = spec.strip()
    candidates = sorted((v for v in versions if _parse_version_tuple(v)),
                        key=lambda v: _parse_version_tuple(v))  # type: ignore[arg-type]
    if not candidates:
        return None
    if spec in ("", "*", "x", "X"):
        return candidates[-1]
    if _EXACT_VERSION.match(spec):
        return spec if spec in candidates else None
    match = re.match(r"^(\d+)\.(\d+)\.(x|\*)$", spec) or re.match(r"^(\d+)\.(x|\*)$", spec)
    if match:
        major = int(match.group(1))
        minor = int(match.group(2)) if match.group(2) not in ("x", "*") else None
        pool = [v for v in candidates if _parse_version_tuple(v)[0] == major
                and (minor is None or _parse_version_tuple(v)[1] == minor)]
        return pool[-1] if pool else None
    # Space-separated AND of comparators: ^a.b.c, ~a.b.c, >=a.b.c, <a.b.c, ...
    lower: tuple[int, int, int] | None = None
    upper: tuple[int, int, int] | None = None
    lower_inclusive, upper_inclusive = True, True
    for part in spec.split():
        if part.startswith("^"):
            base = _parse_version_tuple(part[1:])
            if base is None:
                return None
            lower, lower_inclusive = base, True
            upper = (base[0] + 1, 0, 0) if base[0] > 0 else (
                (0, base[1] + 1, 0) if base[1] > 0 else (0, 0, base[2] + 1))
            upper_inclusive = False
        elif part.startswith("~"):
            base = _parse_version_tuple(part[1:])
            if base is None:
                return None
            lower, lower_inclusive = base, True
            upper, upper_inclusive = (base[0], base[1] + 1, 0), False
        elif part.startswith(">="):
            base = _parse_version_tuple(part[2:])
            if base is None:
                return None
            lower, lower_inclusive = base, True
        elif part.startswith(">"):
            base = _parse_version_tuple(part[1:])
            if base is None:
                return None
            lower, lower_inclusive = base, False
        elif part.startswith("<="):
            base = _parse_version_tuple(part[2:])
            if base is None:
                return None
            upper, upper_inclusive = base, True
        elif part.startswith("<"):
            base = _parse_version_tuple(part[1:])
            if base is None:
                return None
            upper, upper_inclusive = base, False
        elif _EXACT_VERSION.match(part):
            base = _parse_version_tuple(part)
            lower, upper = base, base
            lower_inclusive, upper_inclusive = True, True
        else:
            return None
    pool = []
    for version in candidates:
        parsed = _parse_version_tuple(version)
        if lower is not None and (parsed < lower or (parsed == lower and not lower_inclusive)):
            continue
        if upper is not None and (parsed > upper or (parsed == upper and not upper_inclusive)):
            continue
        pool.append(version)
    return pool[-1] if pool else None


def resolve_dep_tree_npm(name: str, version: str, *,
                         registry_get: Callable[[str], dict] | None = None,
                         max_nodes: int = MAX_DEP_NODES) -> tuple[list[dict], list[str]]:
    """The exact dependency tree of a pinned npm package (limit 4): every transitive
    dep resolved to an exact version through the registry. Returns (packages,
    unresolved): unresolved ranges fail the scan closed instead of being skipped."""
    get = registry_get or _http_get_json
    resolved: dict[str, str] = {name: version}
    unresolved: list[str] = []
    queue = [(name, version)]
    while queue and len(resolved) <= max_nodes:
        current, current_version = queue.pop(0)
        try:
            meta = npm_package_metadata(current, current_version, registry_get=get)
        except ConnectError as exc:
            unresolved.append(f"{current}@{current_version} ({exc})")
            continue
        for dep, spec in meta["dependencies"].items():
            if dep in resolved:
                continue
            packument = get(f"{OFFICIAL_NPM_REGISTRY}/{urllib.parse.quote(dep, safe='@/')}")
            dep_versions = packument.get("versions", {}) if isinstance(packument, dict) else {}
            picked = npm_resolve_range(
                list(dep_versions.keys()) if isinstance(dep_versions, dict) else [], spec)
            if picked is None:
                unresolved.append(f"{dep} ({spec})")
                continue
            resolved[dep] = picked
            queue.append((dep, picked))
    if len(resolved) > max_nodes:
        unresolved.append(f"cây dep vượt {max_nodes} node — không quét hết được")
    packages = [{"ecosystem": "npm", "name": n, "version": v} for n, v in sorted(resolved.items())]
    return packages, unresolved


def resolve_dep_tree_pypi(name: str, version: str, *,
                          registry_get: Callable[[str], dict] | None = None,
                          max_nodes: int = MAX_DEP_NODES) -> tuple[list[dict], list[str]]:
    """Same as :func:`resolve_dep_tree_npm`, for PyPI (PEP 440 specifiers via the
    ``packaging`` library Kite already has transitively). A requirement without a
    specifier is unresolved — an unpinned dep is never silently skipped."""
    try:
        from packaging.requirements import Requirement
        from packaging.version import Version
    except ImportError:
        return [{"ecosystem": "pypi", "name": name, "version": version}], [
            f"{name}=={version} (thư viện packaging không có — không giải được cây dep)"]
    get = registry_get or _http_get_json
    resolved: dict[str, str] = {name: version}
    unresolved: list[str] = []
    queue = [(name, version)]
    while queue and len(resolved) <= max_nodes:
        current, current_version = queue.pop(0)
        try:
            meta = pypi_package_metadata(current, current_version, registry_get=get)
        except ConnectError as exc:
            unresolved.append(f"{current}=={current_version} ({exc})")
            continue
        for raw_req in meta["requires_dist"]:
            try:
                req = Requirement(raw_req)
            except (ValueError, TypeError):
                unresolved.append(f"{current}=={current_version}: requires_dist lạ {raw_req!r}")
                continue
            if req.marker is not None and not req.marker.evaluate():
                continue
            dep = req.name
            if dep in resolved:
                continue
            if not req.specifier:
                unresolved.append(f"{dep} (không ghim version)")
                continue
            doc = get(f"{OFFICIAL_PYPI_REGISTRY}/pypi/{urllib.parse.quote(dep, safe='')}/json")
            releases_map = doc.get("releases", {}) if isinstance(doc, dict) else {}
            if not isinstance(releases_map, dict):
                releases_map = {}
            releases = [v for v, files in releases_map.items() if files]
            matching = []
            for candidate in releases:
                try:
                    if Version(candidate) in req.specifier:
                        matching.append(candidate)
                except ValueError:
                    continue
            matching.sort(key=Version)
            if not matching:
                unresolved.append(f"{dep} ({req.specifier})")
                continue
            resolved[dep] = matching[-1]
            queue.append((dep, matching[-1]))
    if len(resolved) > max_nodes:
        unresolved.append(f"cây dep vượt {max_nodes} node — không quét hết được")
    packages = [{"ecosystem": "pypi", "name": n, "version": v} for n, v in sorted(resolved.items())]
    return packages, unresolved


# --------------------------------------------------------------------- OSV.dev

def osv_querybatch(packages: list[dict], *,
                   http_post: Callable[[str, dict], dict] | None = None) -> list[dict]:
    """Ask OSV.dev about a whole dependency tree in one call (no key needed). Returns
    one entry per package: ``{ecosystem, name, version, vulns: [{id, summary}]}``."""
    post = http_post or (lambda url, payload: _http_post_json(url, payload))
    queries = [{"package": {"name": p["name"], "ecosystem": p["ecosystem"]},
                "version": p["version"]} for p in packages]
    data = post(OSV_QUERYBATCH_URL, {"queries": queries})
    if not isinstance(data, dict):
        raise ConnectError("OSV trả dữ liệu không đúng dạng (không phải object JSON)")
    results = data.get("results", [])
    if not isinstance(results, list) or len(results) != len(packages):
        raise ConnectError("OSV trả results không đúng dạng (phải là danh sách khớp số gói đã hỏi)")
    out = []
    for package, result in zip(packages, results):
        if result is None:
            result = {}
        if not isinstance(result, dict):
            raise ConnectError("OSV trả một result không đúng dạng (không phải object)")
        raw_vulns = result.get("vulns", []) or []
        if not isinstance(raw_vulns, list):
            raise ConnectError("OSV trả vulns không đúng dạng (không phải danh sách)")
        vulns = []
        for vuln in raw_vulns:
            if not isinstance(vuln, dict):
                raise ConnectError("OSV trả một vuln không đúng dạng (không phải object)")
            summary = vuln.get("summary") or vuln.get("details") or ""
            vulns.append({"id": str(vuln.get("id", "")),
                          "summary": str(summary)[:200]})
        out.append({"ecosystem": package["ecosystem"], "name": package["name"],
                    "version": package["version"], "vulns": vulns})
    return out


def osv_findings(packages: list[dict], *,
                 http_post: Callable[[str, dict], dict] | None = None) -> list[Finding]:
    """Limit 4: one bad dep fails the whole package. A ``MAL-*`` record (a package
    OSV knows to be malicious) is critical; any other advisory is high."""
    findings = []
    for entry in osv_querybatch(packages, http_post=http_post):
        for vuln in entry["vulns"]:
            severity = "critical" if vuln["id"].startswith("MAL-") else "high"
            findings.append(Finding(
                rule=f"OSV-{vuln['id']}", severity=severity,
                message=(f"{entry['ecosystem']}/{entry['name']}@{entry['version']}: "
                         f"{vuln['id']}" + (f" — {vuln['summary']}" if vuln["summary"] else "")),
                scanner="osv.dev"))
    return findings


# --------------------------------------------------------------------- MCP client: tools/list (JSON-RPC over stdio)

def mcp_initialize_messages() -> list[dict]:
    return [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "kite-connect", "version": "1.0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]


def _tools_from_message(message) -> list[dict] | None:
    """The tools list from one decoded JSON-RPC message, or None when the
    message is not a tools/list answer. An empty list is a real answer."""
    result = message.get("result") if isinstance(message, dict) else None
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        tools = []
        for tool in result["tools"]:
            if isinstance(tool, dict) and tool.get("name"):
                tools.append({"name": str(tool["name"]),
                              "description": str(tool.get("description", "")),
                              "inputSchema": tool.get("inputSchema", {})})
        return tools
    return None


def parse_tools_list_output(text: str) -> list[dict]:
    """Tool names from a tools/list transcript. Servers may print log lines to stdout;
    only JSON lines with a ``result.tools`` list count — anything else is ignored, and
    no tools list at all is an error, not an empty list."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        tools = _tools_from_message(message)
        if tools is not None:
            return tools
    raise McpClientError("server không trả tools/list (không thấy result.tools)")


def _default_stdio_runner(command: list[str], input_text: str, timeout: int) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(command, input=input_text, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise McpClientError(f"server không trả lời trong {timeout}s") from exc
    except OSError as exc:
        raise McpClientError(f"không chạy được server {command[0]!r}: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


def _list_tools_stdio_live(command: list[str], timeout: int) -> list[dict]:
    """Drive a real MCP server interactively: write the handshake, then read
    until the tools/list answer arrives — stdin stays OPEN while waiting.

    Closing stdin right after writing (what ``subprocess.run(input=...)`` does)
    tells the server to shut down; an async server (FastMCP) can cancel the
    pending tools/list answer before it is written, so the scan flakily fails
    with 'không thấy result.tools' (measured live 25/11: 3/8 under load, and
    the failing transcript held only the initialize answer although stderr
    showed the tools/list request had been processed)."""
    import select

    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except OSError as exc:
        raise McpClientError(f"không chạy được server {command[0]!r}: {exc}") from exc
    # Drain stderr on its own thread, keeping only a bounded tail for error
    # messages. A server that logs more than one pipe buffer (~64 KB) to
    # stderr before answering would otherwise block on the full pipe and
    # never answer — the scan then burns the whole timeout on a healthy
    # server (and a hostile one could pin the scan the same way).
    stderr_tail = bytearray()

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        try:
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    return
                stderr_tail.extend(chunk)
                del stderr_tail[:-65536]
        except (OSError, ValueError):
            return

    drain = threading.Thread(target=_drain_stderr, daemon=True,
                             name="kite-mcp-stderr-drain")
    drain.start()
    tools = None
    try:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            for message in mcp_initialize_messages():
                proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            proc.stdin.flush()
        except BrokenPipeError as exc:
            # The server exited before reading the handshake (e.g. `echo`):
            # its stdin is gone, so the write has nowhere to go. A dead
            # server is a failed tools/list, not a scan crash — the caller
            # turns McpClientError into a `tools-list-failed` finding instead
            # of the endpoint returning HTTP 500 (measured 26/11: the race
            # fired ~2/3 of parallel scans of an exiting command).
            raise McpClientError(
                "server thoát trước khi nhận handshake (broken pipe)") from exc
        # NOTE: stdin stays open here on purpose (see docstring).
        deadline = time.monotonic() + timeout
        buf = b""
        total_read = 0
        out_fd = proc.stdout.fileno()
        while tools is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                raise McpClientError(f"server không trả lời trong {timeout}s")
            ready, _, _ = select.select([out_fd], [], [], remaining)
            if not ready:
                proc.kill()
                raise McpClientError(f"server không trả lời trong {timeout}s")
            chunk = os.read(out_fd, 65536)
            if not chunk:
                break  # EOF without a tools/list answer
            total_read += len(chunk)
            buf += chunk
            # A hostile or broken server must not grow this buffer without
            # bound (endless bytes with no newline, or one giant line): the
            # scan fails closed instead of exhausting the host's memory.
            if len(buf) > MAX_STDIO_LINE_BYTES or total_read > MAX_STDIO_TOTAL_BYTES:
                proc.kill()
                raise McpClientError(
                    "server trả dữ liệu stdout quá lớn khi liệt kê tool — "
                    "quét thất bại (fail-closed)")
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode("utf-8", "replace").strip()
                if not text.startswith("{"):
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                tools = _tools_from_message(message)
                if tools is not None:
                    break
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        drain.join(timeout=2)
    if tools is not None:
        return tools
    # EOF without an answer: the server died or never spoke MCP — say why.
    if proc.returncode not in (0, None):
        err = bytes(stderr_tail).decode("utf-8", "replace")
        raise McpClientError(f"server thoát mã {proc.returncode}: {err.strip()[-500:]}")
    raise McpClientError("server không trả tools/list (không thấy result.tools)")


def list_tools_stdio(command: list[str], *, timeout: int = 30,
                     runner: Callable[[list[str], str, int], tuple[int, str, str]] | None = None
                     ) -> list[dict]:
    """Run an MCP server on stdio and ask what tools it exposes (initialize ->
    notifications/initialized -> tools/list). This is Kite's first MCP client: the repo
    had none (grep tools/list/jsonrpc = 0 before Gói 5). A mocked ``runner`` takes the
    whole transcript at once (tests); the real path drives the server interactively
    (see :func:`_list_tools_stdio_live`)."""
    if (not isinstance(command, list) or not command
            or not all(isinstance(part, str) and part for part in command)):
        raise McpClientError("lệnh chạy MCP server trống hoặc không phải chuỗi")
    if runner is not None:
        payload = "\n".join(json.dumps(m) for m in mcp_initialize_messages()) + "\n"
        returncode, stdout, stderr = runner(list(command), payload, timeout)
        if returncode != 0:
            raise McpClientError(f"server thoát mã {returncode}: {stderr.strip()[-500:]}")
        return parse_tools_list_output(stdout)
    return _list_tools_stdio_live(list(command), timeout)


def list_tools_remote(url: str, headers: dict | None = None, *, timeout: int = 30,
                      http_post: Callable | None = None) -> list[dict]:
    """tools/list over Streamable HTTP: POST initialize, keep the Mcp-Session-Id the
    server answers with, POST tools/list. A server that does not speak MCP over HTTP
    fails the probe — fail closed, not 'assume fine'."""
    import urllib.request as _request

    def default_post(target: str, payload: dict, post_headers: dict):
        req = _request.Request(target, data=json.dumps(payload).encode("utf-8"),
                               headers={"Content-Type": "application/json",
                                        "Accept": "application/json, text/event-stream",
                                        **post_headers})
        try:
            with _request.urlopen(req, timeout=timeout) as response:
                return response.status, dict(response.headers), response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except TRANSPORT_ERRORS as read_exc:
                raise McpClientError(
                    f"mạng không tới được remote MCP {target}: {read_exc}") from read_exc
            return exc.code, dict(exc.headers or {}), body
        except TRANSPORT_ERRORS as exc:
            raise McpClientError(f"mạng không tới được remote MCP {target}: {exc}") from exc

    if not isinstance(url, str) or not url:
        raise McpClientError(f"địa chỉ remote MCP không đúng dạng: {url!r}")
    post = http_post or default_post
    base_headers = dict(headers or {})
    status, resp_headers, body = post(url, mcp_initialize_messages()[0], base_headers)
    if status >= 400:
        raise McpClientError(f"remote MCP initialize trả HTTP {status}")
    session_id = resp_headers.get("Mcp-Session-Id") or resp_headers.get("mcp-session-id")
    if session_id:
        base_headers["Mcp-Session-Id"] = session_id
    status, _headers, body = post(url, mcp_initialize_messages()[2], base_headers)
    if status >= 400:
        raise McpClientError(f"remote MCP tools/list trả HTTP {status}")
    # A Streamable HTTP answer may be SSE (data: {...} lines) or plain JSON.
    text = body
    if "data:" in body:
        text = "\n".join(line[5:].strip() for line in body.splitlines()
                         if line.strip().startswith("data:"))
    return parse_tools_list_output(text)


# --------------------------------------------------------------------- MCPiranha (source scan)

def mcpiranha_available() -> bool:
    return shutil.which("mcpiranha") is not None


def _default_mcpiranha_runner(command: list[str], timeout: int) -> tuple[int, str, str]:
    if shutil.which("mcpiranha") is None:
        raise ScannerMissingError(
            "không tìm thấy binary mcpiranha — cài mcpiranha 0.4.1 (ngoài pyproject: "
            "nó đòi mcp>=2.3, xung đột với mcp<2 của Kite) rồi quét lại")
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ConnectError(f"mcpiranha không xong trong {timeout}s") from exc
    except OSError as exc:
        raise ConnectError(f"không chạy được mcpiranha: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


def run_mcpiranha(path: Path, *,
                  runner: Callable[[list[str], int], tuple[int, str, str]] | None = None,
                  timeout: int = 180) -> tuple[list[Finding], str]:
    """Scan MCP source with MCPiranha (``scan <path> --format json`` — verified live
    25/11). Returns (findings, scanner_version). A finding's rule is the MCPiranha
    rule id (vd MCP-SRC-002), so the report names the exact rule that fired."""
    run = runner or _default_mcpiranha_runner
    returncode, stdout, stderr = run(["mcpiranha", "scan", str(path), "--format", "json"], timeout)
    try:
        data = json.loads(stdout)
    except ValueError:
        if returncode != 0:
            raise ConnectError(f"mcpiranha thoát mã {returncode}: {stderr.strip()[-500:]}")
        raise ConnectError("mcpiranha trả output không phải JSON")
    if not isinstance(data, dict):
        raise ConnectError("mcpiranha trả JSON không phải object")
    raw_findings = data.get("findings", []) or []
    if not isinstance(raw_findings, list):
        raise ConnectError("mcpiranha trả findings không phải danh sách")
    findings = []
    for raw in raw_findings:
        if not isinstance(raw, dict):
            raise ConnectError("mcpiranha trả một finding không đúng dạng")
        location = raw.get("location", {}) or {}
        if not isinstance(location, dict):
            location = {}
        where = ""
        if location.get("file"):
            where = str(location["file"])
            if location.get("line"):
                where += f":{location['line']}"
        evidence = raw.get("evidence", []) or []
        message = str(raw.get("title", raw.get("rule_id", "")))
        if raw.get("rationale"):
            message += f" — {raw['rationale']}"
        elif evidence:
            message += f" — {evidence[0].get('text', '')}"
        findings.append(Finding(rule=str(raw.get("rule_id", "MCPIRANHA")),
                                severity=str(raw.get("severity", "medium")).lower(),
                                message=message, scanner="mcpiranha", location=where))
    return findings, str(data.get("scanner_version", MCPIRANHA_VERSION))


# --------------------------------------------------------------------- skill scanner adapter (worker (a) plugs in here)

class SkillScanner(Protocol):
    """Adapter for a skill scanner chosen by worker (a)'s evaluation. The adapter
    receives (command, pinned version) from that evaluation; it scans a skill's files
    and returns a ScanReport in the same shape as every other scan."""
    name: str
    version: str

    def scan(self, path: Path, *, timeout: int = 120) -> ScanReport: ...


SKILL_SCANNERS: dict[str, SkillScanner] = {}


def register_skill_scanner(scanner: SkillScanner) -> None:
    SKILL_SCANNERS[scanner.name] = scanner


def skill_scanner_names() -> list[str]:
    return sorted(SKILL_SCANNERS)


def get_skill_scanner(name: str) -> SkillScanner:
    scanner = SKILL_SCANNERS.get(name) if isinstance(name, str) else None
    if scanner is None:
        raise ScannerMissingError(
            f"chưa có skill scanner tên {name!r} — worker (a) đang đánh giá 4 ứng viên "
            "(agent-skill-scanner, Argus, skillshield, cisco-ai-skill-scanner); "
            "skill vẫn bị khóa cho tới khi một adapter được đăng ký")
    return scanner


def scan_skill(path: Path, *, scanner_name: str, timeout: int = 120) -> ScanReport:
    scanner = get_skill_scanner(scanner_name)
    report = scanner.scan(Path(path), timeout=timeout)
    if not isinstance(report, ScanReport):
        raise ConnectError(f"skill scanner {scanner_name!r} trả báo cáo không đúng dạng")
    return report


# --------------------------------------------------------------------- skill scanner adapters (chosen by evaluation)
#
# Gate rules (from worker (a2)'s report, measured 25/11 on 4 samples):
# - skillshield: block unless every result has risk_level "SAFE" AND "unscanned"
#   is empty. Exit 0 = clean, 1 = flagged; any other code is an error.
# - Argus: block unless exit 0 (its own gate is failOn "high"). Its JSON carries
#   findings with ruleId/severity/message/target.
# - The pair gate (DEFAULT_SKILL_SCANNER) passes only when BOTH are clean.
# Both adapters invoke external binaries and fail closed when the binary is
# missing (ScannerMissingError) — the scan never silently passes.

RunnerFn = Callable[[list[str], int], tuple[int, str, str]]


def _default_cli_runner(command: list[str], timeout: int) -> tuple[int, str, str]:
    """Run an external scanner binary. Missing binary -> ScannerMissingError (fail
    closed); timeout / OS error -> ConnectError. Exit-code meaning is the caller's."""
    if shutil.which(command[0]) is None:
        raise ScannerMissingError(f"không tìm thấy binary {command[0]!r} — chưa cài scanner")
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ConnectError(f"scanner {command[0]!r} không xong trong {timeout}s") from exc
    except OSError as exc:
        raise ConnectError(f"không chạy được scanner {command[0]!r}: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


def _parse_json_output(stdout: str, *, scanner: str) -> dict:
    try:
        data = json.loads(stdout)
    except ValueError as exc:
        raise ConnectError(f"{scanner} trả output không phải JSON") from exc
    if not isinstance(data, dict):
        raise ConnectError(f"{scanner} trả JSON không phải object")
    return data


class SkillShieldScanner:
    """skillshield (PyPI, MIT, zero runtime deps) — the main skill gate."""

    name = "skillshield"
    version = SKILLSHIELD_VERSION

    def __init__(self, runner: RunnerFn | None = None) -> None:
        self._runner = runner or _default_cli_runner

    def scan(self, path: Path, *, timeout: int = 120) -> ScanReport:
        returncode, stdout, stderr = self._runner(
            ["skillshield", "scan", str(path), "--format", "json"], timeout)
        if returncode not in (0, 1):
            raise ConnectError(f"skillshield thoát mã {returncode}: {stderr.strip()[-500:]}")
        data = _parse_json_output(stdout, scanner="skillshield")
        findings: list[Finding] = []
        failed = False
        results = data.get("results", []) or []
        if not isinstance(results, list):
            raise ConnectError("skillshield trả results không phải danh sách")
        for result in results:
            if not isinstance(result, dict):
                raise ConnectError("skillshield trả một result không đúng dạng")
            if str(result.get("risk_level", "")).upper() != "SAFE":
                failed = True
            raw_findings = result.get("findings", []) or []
            if not isinstance(raw_findings, list):
                raise ConnectError("skillshield trả findings không phải danh sách")
            for raw in raw_findings:
                if not isinstance(raw, dict):
                    raise ConnectError("skillshield trả một finding không đúng dạng")
                name = str(raw.get("name", "")).strip()
                desc = str(raw.get("description", "")).strip()
                message = f"{name}: {desc}"[:500] if name else desc[:500]
                findings.append(Finding(
                    rule=str(raw.get("id", "skillshield")),
                    severity=str(raw.get("severity", "medium")).lower(),
                    message=message, scanner="skillshield",
                    location=str(result.get("skill", ""))))
        unscanned = data.get("unscanned", []) or []
        if unscanned:
            failed = True
            findings.append(Finding(
                rule="unscanned-files", severity="high",
                message=(f"skillshield bỏ qua {len(unscanned)} mục chưa quét: "
                         f"{', '.join(str(u) for u in unscanned[:5])}"),
                scanner="skillshield"))
        if any(f.severity in FAIL_SEVERITIES for f in findings):
            failed = True
        return make_report("fail" if failed else "pass", findings,
                           "skillshield", SKILLSHIELD_VERSION, scanned_at=utcnow_iso())


class ArgusScanner:
    """Argus of MCP (npm @kurtfrancisco/argus, MIT, zero deps) — the mandatory
    companion: the only evaluated candidate that catches plain-language
    exfiltration, and the only one with a tools-description scan (-t)."""

    name = "argus"
    version = ARGUS_VERSION

    def __init__(self, runner: RunnerFn | None = None) -> None:
        self._runner = runner or _default_cli_runner

    def _command(self, mode_args: list[str]) -> list[str]:
        # Prefer a preinstalled `argus` binary (the deployed image preinstalls it);
        # otherwise fall back to npx with the pinned package (downloads on first use).
        if shutil.which("argus") is not None:
            return ["argus", *mode_args]
        return ["npx", "--yes", f"{ARGUS_PACKAGE}@{ARGUS_VERSION}", *mode_args]

    def _parse_findings(self, stdout: str) -> tuple[list[Finding], str]:
        data = _parse_json_output(stdout, scanner="argus")
        raw_findings = data.get("findings", []) or []
        if not isinstance(raw_findings, list):
            raise ConnectError("argus trả findings không phải danh sách")
        findings: list[Finding] = []
        for raw in raw_findings:
            if not isinstance(raw, dict):
                raise ConnectError("argus trả một finding không đúng dạng")
            findings.append(Finding(
                rule=str(raw.get("ruleId", "argus")),
                severity=str(raw.get("severity", "medium")).lower(),
                message=str(raw.get("message", "") or raw.get("title", ""))[:500],
                scanner="argus", location=str(raw.get("target", ""))))
        tool_info = data.get("tool") or {}
        version = str(tool_info.get("version", ARGUS_VERSION)) if isinstance(tool_info, dict) \
            else ARGUS_VERSION
        return findings, version

    def _decide(self, findings: list[Finding], returncode: int) -> tuple[list[Finding], bool]:
        """Argus's own gate is its exit code (failOn "high"): exit 1 means it
        flagged something. If it tripped but no single finding is critical/high,
        keep the trip visible with a summary finding so the scan still fails."""
        failed = returncode != 0 or any(f.severity in FAIL_SEVERITIES for f in findings)
        if failed and not any(f.severity in FAIL_SEVERITIES for f in findings):
            findings = list(findings) + [Finding(
                rule="argus-flagged", severity="high",
                message=(f"argus gắn cờ {len(findings)} finding "
                         "(dưới ngưỡng critical/high riêng lẻ nhưng vượt ngưỡng "
                         "chặn của chính argus)"),
                scanner="argus")]
        return findings, failed

    def scan(self, path: Path, *, timeout: int = 120) -> ScanReport:
        """Scan a skill directory (-s mode)."""
        returncode, stdout, stderr = self._runner(
            self._command(["-s", str(path), "--no-default-roots", "-f", "json",
                           "--no-color"]), timeout)
        if returncode not in (0, 1):
            raise ConnectError(f"argus thoát mã {returncode}: {stderr.strip()[-500:]}")
        findings, version = self._parse_findings(stdout)
        findings, failed = self._decide(findings, returncode)
        return make_report("fail" if failed else "pass", findings,
                           "argus", version, scanned_at=utcnow_iso())

    def scan_tools(self, tools: list[dict], *, timeout: int = 120
                   ) -> tuple[list[Finding], str, bool]:
        """Scan MCP tool descriptions (-t mode) from a tools/list dump.
        Returns (findings, version, failed). The dump shape is {"tools": [...]}
        with each tool's name/description/inputSchema, exactly what
        parse_tools_list_output produces."""
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tmp:
            json.dump({"tools": tools}, tmp)
            tmp_path = tmp.name
        try:
            returncode, stdout, stderr = self._runner(
                self._command(["-t", tmp_path, "--no-default-roots", "-f", "json",
                               "--no-color"]), timeout)
        finally:
            os.unlink(tmp_path)
        if returncode not in (0, 1):
            raise ConnectError(f"argus thoát mã {returncode}: {stderr.strip()[-500:]}")
        findings, version = self._parse_findings(stdout)
        findings, failed = self._decide(findings, returncode)
        return findings, version, failed


class SkillPairScanner:
    """The pair gate: skillshield AND Argus must both be clean. A skill is
    enabled only when this composite passes."""

    name = "skillshield+argus"
    version = f"{SKILLSHIELD_VERSION}+{ARGUS_VERSION}"

    def __init__(self, shield: SkillShieldScanner | None = None,
                 argus: ArgusScanner | None = None) -> None:
        self._shield = shield or SkillShieldScanner()
        self._argus = argus or ArgusScanner()

    def scan(self, path: Path, *, timeout: int = 120) -> ScanReport:
        shield_report = self._shield.scan(Path(path), timeout=timeout)
        argus_report = self._argus.scan(Path(path), timeout=timeout)
        findings = list(shield_report.findings) + list(argus_report.findings)
        failed = shield_report.verdict != "pass" or argus_report.verdict != "pass"
        return make_report("fail" if failed else "pass", findings,
                           "skillshield+argus", self.version, scanned_at=utcnow_iso())


register_skill_scanner(SkillShieldScanner())
register_skill_scanner(ArgusScanner())
register_skill_scanner(SkillPairScanner())


def _argus_tools_findings(tools: list[dict], *, runner: RunnerFn | None = None
                          ) -> tuple[list[Finding], bool]:
    """Argus -t over a tools/list dump. Returns (findings, ran). Fail closed:
    a missing binary or a CLI error becomes a high finding, never a silent pass.
    Empty tool list -> nothing to scan (no findings, ran=False)."""
    if not tools:
        return [], False
    argus = ArgusScanner(runner=runner)
    try:
        findings, _version, _failed = argus.scan_tools(tools)
    except ScannerMissingError as exc:
        return [Finding(rule="scanner-missing", severity="high", message=str(exc),
                        scanner="argus")], True
    except ConnectError as exc:
        return [Finding(rule="argus-error", severity="high", message=str(exc),
                        scanner="argus")], True
    return findings, True


# --------------------------------------------------------------------- package download (host: HTTPS GET only, never executes)

def download_package_file(url: str, *, expected_sha256: str | None = None,
                          expected_sha512: str | None = None,
                          http_get: Callable[[str], bytes] | None = None) -> bytes:
    """Fetch a package file on the host (network decision (b)). The host only moves
    bytes and checks hashes — it never extracts or executes them. The sha256 (PyPI)
    or sha512 (npm) check happens here, before the bytes go anywhere near a container."""
    get = http_get or _http_get_bytes
    data = get(url)
    if not isinstance(data, (bytes, bytearray)):
        raise ConnectError("tải gói trả dữ liệu không phải bytes — dừng lại")
    data = bytes(data)
    if expected_sha256:
        if not isinstance(expected_sha256, str) or not hmac.compare_digest(
                hashlib.sha256(data).hexdigest().encode("utf-8", "surrogatepass"),
                expected_sha256.lower().encode("utf-8", "surrogatepass")):
            raise PackageHashMismatchError(
                "sha256 của file tải về không khớp metadata registry — dừng lại")
    if expected_sha512 and not verify_tarball_bytes(data, expected_sha512):
        raise PackageHashMismatchError(
            "sha512 của file tải về không khớp metadata registry — dừng lại")
    return data


# --------------------------------------------------------------------- scan container (Docker; mocked in tests here)

@contextmanager
def scan_container_args(settings, *, name: str, pkg_dir: Path):
    """``docker run`` args for the throw-away scan container, reusing
    ``docker_run_args`` from ``sandbox.py`` (``--rm``, caps dropped, no-new-privileges,
    memory/pids limits, ``network=none``). The workspace ``docker_run_args`` always
    mounts is a fresh EMPTY temp dir — never the real workspace, never a secret — and
    the package dir is mounted read-only at ``/pkg``. No live run happens on this VM
    (no Docker here); the args are unit-tested with a mocked runner and the live run
    is a remaining gate for CI/EC2."""
    from .sandbox import docker_run_args

    pkg_dir = Path(pkg_dir).resolve()
    with tempfile.TemporaryDirectory(prefix="kite-scan-") as empty:
        args = docker_run_args(settings, name=name, workspace=Path(empty), network="none")
        args[-1:-1] = ["-v", f"{pkg_dir}:/pkg:ro"]
        yield args


def container_scan_script(ecosystem: str, pkg_filename: str, server_command: list[str]) -> str:
    """What runs inside the scan container: install the verified package offline with
    scripts disabled, then exec the MCP server so its stdio can be listed. npm's
    ``--ignore-scripts`` blocks preinstall/install/postinstall AND the node-gyp
    rebuild path (verified live 25/11 on a sample with a postinstall marker +
    ``binding.gyp``: no marker, no ``build/`` dir with the flag; the marker appeared
    without it). It does NOT block code that runs at require/import time — that code
    runs inside this throw-away container, never on the host, and at real run time it
    runs natively on EC2, which is the accepted residual risk (limit 5)."""
    if ecosystem == "npm":
        install = (f"mkdir -p /tmp/scan && cd /tmp/scan && npm install --ignore-scripts "
                   f"--no-audit --no-fund /pkg/{pkg_filename}")
    elif ecosystem == "pypi":
        if not pkg_filename.endswith(".whl"):
            raise ConnectError("PyPI sdist cần bước build (chạy code) — chỉ nhận wheel; "
                               "package này bị chặn")
        install = (f"mkdir -p /tmp/scan && python3 -m pip install --no-deps --quiet "
                   f"--target /tmp/scan /pkg/{pkg_filename}")
    else:
        raise ConnectError(f"ecosystem không hỗ trợ: {ecosystem!r}")
    quoted = " ".join(_shell_quote(part) for part in server_command)
    return f"{install} && exec {quoted}"


def _shell_quote(part: str) -> str:
    import shlex
    return shlex.quote(part)


def _default_container_runner(args: list[str], input_text: str, timeout: int
                              ) -> tuple[int, str, str]:
    if shutil.which("docker") is None:
        raise ConnectError("không có docker trên máy này — kiểm chứng container quét live "
                           "cần Docker (CI/EC2)")
    try:
        proc = subprocess.run(args, input=input_text, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise McpClientError(f"scan container không trả lời trong {timeout}s") from exc
    except OSError as exc:
        raise ConnectError(f"không chạy được docker: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


def list_tools_in_container(settings, *, pkg_dir: Path, pkg_filename: str,
                            ecosystem: str, server_command: list[str], timeout: int = 120,
                            runner: Callable[[list[str], str, int], tuple[int, str, str]] | None = None
                            ) -> list[dict]:
    """Install the verified package offline in the scan container and list the tools
    its MCP server exposes, over the container's stdio. The server's code runs only
    inside the throw-away container."""
    run = runner or _default_container_runner
    script = container_scan_script(ecosystem, pkg_filename, server_command)
    payload = "\n".join(json.dumps(m) for m in mcp_initialize_messages()) + "\n"
    with scan_container_args(settings, name=f"kite-scan-{os.urandom(4).hex()}",
                             pkg_dir=pkg_dir) as args:
        # docker_run_args puts the image last; the command goes between the flags and it.
        full = args[:-1] + ["sh", "-c", script, args[-1]]
        returncode, stdout, stderr = run(full, payload, timeout)
    if returncode != 0:
        raise McpClientError(f"scan container thoát mã {returncode}: {stderr.strip()[-500:]}")
    return parse_tools_list_output(stdout)


# --------------------------------------------------------------------- scan orchestration

def _finding(rule: str, severity: str, message: str, scanner: str = "") -> Finding:
    return Finding(rule=rule, severity=severity, message=message, scanner=scanner)


def scan_tool_config(tool: dict, *, state_dir: Path, now: float | None = None,
                     http_post: Callable[[str, dict], dict] | None = None,
                     http_get: Callable[[str], bytes] | None = None,
                     registry_get: Callable[[str], dict] | None = None,
                     runner: Callable[[list[str], str, int], tuple[int, str, str]] | None = None,
                     mcpiranha_runner: Callable[[list[str], int], tuple[int, str, str]] | None = None,
                     container_runner: Callable[[list[str], str, int], tuple[int, str, str]] | None = None,
                     argus_runner: RunnerFn | None = None,
                     remote_headers: dict | None = None, settings=None) -> ScanReport:
    """Scan one registry entry and return its report (does not save it; see
    :func:`scan_tool`). Dispatches by kind; every branch fails closed.
    Malformed registry data (a hand-edited ``config=42``, an unknown kind)
    is a saved fail report with the reason — never a crash escaping as
    HTTP 500 with no trace."""
    scanned_at = utcnow_iso(now)
    if not isinstance(tool, dict):
        return make_report("fail", [_finding(
            "config-invalid", "high",
            "mục registry không đúng dạng (không phải object) — sửa lại mục rồi quét lại",
            "kite-connect")], "kite-connect", "1.0", scanned_at=scanned_at)
    kind = tool.get("kind")
    raw_config = tool.get("config", {})
    config_invalid = not isinstance(raw_config, dict)
    config = raw_config if isinstance(raw_config, dict) else {}
    if kind in ("local", "source"):
        report = _scan_source(tool, config, scanned_at, state_dir=state_dir,
                              mcpiranha_runner=mcpiranha_runner,
                              runner=runner, argus_runner=argus_runner)
    elif kind == "package":
        report = _scan_package(tool, config, state_dir, scanned_at, now=now, http_post=http_post,
                               http_get=http_get, registry_get=registry_get,
                               container_runner=container_runner, settings=settings,
                               argus_runner=argus_runner)
    elif kind == "remote":
        report = _scan_remote(tool, config, scanned_at, remote_headers=remote_headers,
                              argus_runner=argus_runner)
    elif kind == "skill":
        report = _scan_skill_entry(tool, config, scanned_at, state_dir=state_dir)
    else:
        return make_report("fail", [_finding(
            "kind-invalid", "high",
            f"kind không hỗ trợ: {kind!r} — sửa lại loại mục rồi quét lại",
            "kite-connect")], "kite-connect", "1.0", scanned_at=scanned_at)
    if config_invalid:
        report.findings.insert(0, _finding(
            "config-invalid", "high",
            f"config của mục không đúng dạng (không phải object): {raw_config!r} — "
            "sửa lại config rồi quét lại", "kite-connect"))
        report.verdict = "fail"
    return report


def _scan_source(tool: dict, config: dict, scanned_at: str, *,
                 state_dir: Path | None = None,
                 mcpiranha_runner=None, runner=None, argus_runner=None) -> ScanReport:
    findings: list[Finding] = []
    tools: list[str] = []
    listed: list[dict] = []
    # Default before the branch: a declared-but-missing path must still
    # produce a fail report below, never crash on an unbound version.
    scanner_version = MCPIRANHA_VERSION
    path = config.get("path")
    if isinstance(path, str) and path.strip():
        source = source_candidate(path, state_dir)
        try:
            is_dir = source.is_dir()
        except (OSError, ValueError):
            is_dir = False
        if not is_dir:
            findings.append(_finding("source-missing", "high",
                                     f"mã nguồn MCP không phải thư mục: {path!r}",
                                     "kite-connect"))
        elif system_source_path(path, state_dir):
            # Same law as the API door, enforced again at the scan layer:
            # a hand-edited registry pointing at /etc (or a subdirectory
            # of a system root, or a symlink into one) must never send
            # MCPiranha walking a system tree — fail with a report.
            findings.append(_finding(
                "source-missing", "high",
                f"mã nguồn MCP là thư mục hệ thống: {path!r} — khai thư mục chứa "
                "mã nguồn MCP, không quét thư mục hệ thống", "kite-connect"))
        else:
            try:
                piranha_findings, version = run_mcpiranha(source,
                                                          runner=mcpiranha_runner)
                findings.extend(piranha_findings)
                scanner_version = version
            except ScannerMissingError as exc:
                findings.append(_finding("scanner-missing", "high", str(exc), "kite-connect"))
                scanner_version = MCPIRANHA_VERSION
            except ConnectError as exc:
                # Scanner có mặt nhưng quét hỏng (timeout, thoát mã khác 0,
                # output không phải JSON): vẫn phải có report fail được lưu
                # để mục hiện trạng thái quét hỏng — trước đây lỗi này lan
                # ra route thành 400 và không report nào được lưu.
                findings.append(_finding("scanner-error", "high",
                                         f"mcpiranha quét hỏng: {exc}", "kite-connect"))
                scanner_version = MCPIRANHA_VERSION
    elif path:
        # Registry sửa tay có thể chứa path không phải chuỗi (vd số): API
        # chặn ở cửa vào, nhưng tầng quét không được crash vì dữ liệu
        # hỏng — coi như không có mã nguồn để quét (fail có report).
        findings.append(_finding("source-missing", "high",
                                 f"mã nguồn MCP không phải thư mục: {path!r}",
                                 "kite-connect"))
    else:
        findings.append(_finding("source-missing", "high",
                                 "MCP local không khai path mã nguồn — không quét được",
                                 "kite-connect"))
    command = config.get("command")
    tools_listed = False
    if (isinstance(command, list) and command
            and all(isinstance(part, str) and part for part in command)):
        try:
            listed = list_tools_stdio(list(command), runner=runner)
            tools = [t["name"] for t in listed]
            tools_listed = True
        except McpClientError as exc:
            findings.append(_finding("tools-list-failed", "high",
                                     f"không liệt kê được tool của server: {exc}", "kite-connect"))
    else:
        # No runnable command = no server whose tools could be listed and
        # nothing for the owner to enable: fail closed instead of letting
        # a clean source scan pass a tool that cannot run (a string/dict
        # command from a hand-edited registry lands here too, never
        # silently split into characters).
        findings.append(_finding(
            "tools-list-failed", "high",
            "MCP local không khai config.command là danh sách lệnh hợp lệ — "
            "không chạy được server để liệt kê tool", "kite-connect"))
    label = "mcpiranha+tools-list"
    if listed:
        # Argus -t over the tools/list dump: the only evaluated layer that
        # catches poisoned tool descriptions (MCPiranha's AST reads code, not
        # descriptions). Fail closed when the binary is missing.
        argus_findings, _ran = _argus_tools_findings(listed, runner=argus_runner)
        findings.extend(argus_findings)
        label += "+argus"
    verdict = decide_verdict(findings)
    return make_report(verdict, findings, label, scanner_version,
                       scanned_at=scanned_at, tools=tools, tools_listed=tools_listed)


def _scan_package(tool: dict, config: dict, state_dir: Path, scanned_at: str, *,
                  now=None, http_post=None, http_get=None, registry_get=None,
                  container_runner=None, settings=None, argus_runner=None) -> ScanReport:
    from .sandbox import SandboxSettings

    findings: list[Finding] = []
    tools: list[str] = []
    listed: list[dict] = []
    ecosystem = config.get("ecosystem", "npm")
    name, version = config.get("package", ""), config.get("version", "")
    registry = config.get("registry", OFFICIAL_NPM_REGISTRY if ecosystem == "npm"
                          else OFFICIAL_PYPI_REGISTRY)
    try:
        validate_package_spec(ecosystem, name, version, registry)
    except ConnectError as exc:
        return make_report("fail", [_finding("bad-package-spec", "high", str(exc), "kite-connect")],
                           "kite-connect", "1.0", scanned_at=scanned_at)
    get = registry_get or _http_get_json
    quarantined = False
    try:
        if ecosystem == "npm":
            meta = npm_package_metadata(name, version, registry_get=get)
            published_at, integrity = meta["published_at"], meta["integrity_sha512"]
            file_url, sha256 = meta["tarball_url"], None
            filename = "package.tgz"
            dep_packages, unresolved = resolve_dep_tree_npm(name, version, registry_get=get)
        else:
            meta = pypi_package_metadata(name, version, registry_get=get)
            published_at, integrity = meta["published_at"], None
            file_url, sha256 = meta["file_url"], meta["integrity_sha256"]
            filename = "package.whl" if meta.get("packagetype") == "bdist_wheel" else "package.tar.gz"
            dep_packages, unresolved = resolve_dep_tree_pypi(name, version, registry_get=get)
        quarantined, reason = quarantine_check(published_at, now=now)
        if quarantined:
            findings.append(_finding("quarantine", "medium", reason, "kite-connect"))
        for item in unresolved:
            findings.append(_finding("unresolved-dep", "high",
                                     f"không giải được dep trong cây: {item}", "kite-connect"))
        findings.extend(osv_findings(dep_packages, http_post=http_post))
        # Download on the host (bytes only) and hash-check before anything else touches it.
        try:
            data = download_package_file(file_url, expected_sha256=sha256,
                                         expected_sha512=integrity, http_get=http_get)
        except PackageHashMismatchError as exc:
            findings.append(_finding("lock-hash-mismatch", "high", str(exc), "kite-connect"))
            verdict = decide_verdict(findings, quarantined=quarantined)
            return make_report(verdict, findings, "osv.dev+lock", "1.0", scanned_at=scanned_at)
    except (ConnectError, *TRANSPORT_ERRORS,
            TypeError, AttributeError, KeyError, IndexError, ValueError) as exc:
        # Hạ tầng quét package hỏng giữa chừng (registry/OSV/mạng không tới
        # được, metadata thiếu, tải gói lỗi mạng): vẫn lưu report fail như
        # đường mcpiranha — trước đây lỗi này lan ra route thành 400 và lần
        # quét hỏng không để lại dấu vết nào. Finding đã gom được trước khi
        # hỏng (quarantine, unresolved-dep, OSV) giữ nguyên trong report.
        # TRANSPORT_ERRORS ở đây bắt cả lỗi vận chuyển thô lọt qua một
        # registry_get/http_get/http_post được tiêm vào (không qua _http_*):
        # vẫn phải thành package-error, không được thoát thành 500 trần.
        # TypeError/AttributeError/KeyError/IndexError/ValueError là lưới
        # cuối cho hình dạng metadata/OSV méo lọt qua các guard tường minh
        # ở npm_package_metadata/pypi_package_metadata/osv_querybatch:
        # dữ liệu registry méo hình dạng cũng thành package-error được
        # lưu, không bao giờ thành crash không report.
        detail = (f"mạng/registry không tới được: {exc}"
                  if isinstance(exc, TRANSPORT_ERRORS) else str(exc))
        findings.append(_finding("package-error", "high",
                                 f"quét package hỏng: {detail}", "kite-connect"))
        verdict = decide_verdict(findings, quarantined=quarantined)
        return make_report(verdict, findings, "kite-connect", "1.0", scanned_at=scanned_at)
    lock: dict = {"version": version, "integrity_sha512": sha512_hex(data),
                  "published_at": published_at, "registry": registry}
    if sha256:
        lock["integrity_sha256"] = sha256
    tool["lock"] = lock
    # List the tools inside the throw-away container, offline, scripts disabled.
    server_command = package_runtime_command(config)
    tools_listed = False
    try:
        with tempfile.TemporaryDirectory(prefix="kite-pkg-") as pkg_dir:
            (Path(pkg_dir) / filename).write_bytes(data)
            listed = list_tools_in_container(
                settings or SandboxSettings(), pkg_dir=Path(pkg_dir), pkg_filename=filename,
                ecosystem=ecosystem, server_command=server_command,
                runner=container_runner)
            tools = [t["name"] for t in listed]
            tools_listed = True
    except (McpClientError, ConnectError) as exc:
        findings.append(_finding("container-tools-list-failed", "high",
                                 f"không liệt kê được tool trong container quét: {exc}",
                                 "kite-connect"))
    label = "osv.dev+mcpiranha-container"
    if listed:
        argus_findings, _ran = _argus_tools_findings(listed, runner=argus_runner)
        findings.extend(argus_findings)
        label += "+argus"
    verdict = decide_verdict(findings, quarantined=quarantined)
    return make_report(verdict, findings, label, "1.0",
                       scanned_at=scanned_at, tools=tools, tools_listed=tools_listed,
                       extra={"runtime_warning": RUNTIME_WARNING})


def default_server_command(ecosystem: str, name: str, version: str) -> list[str]:
    if ecosystem == "npm":
        return ["npx", "-y", f"{name}@{version}"]
    return ["uvx", f"{name}=={version}"]


def package_runtime_command(config: dict) -> list[str]:
    """The command a package MCP server actually runs with — in the scan
    container, in the connection probe, and at real chat time
    (:func:`owner_mcp_entries`). The owner-declared ``server_command``
    (runner + pinned package + the server's own args, e.g. the allowed
    directory for server-filesystem) wins verbatim, args in order, when it
    is a non-empty list of non-empty strings; anything missing or malformed
    falls back to the default pinned command instead of merging a broken
    command into opencode.json."""
    config = config if isinstance(config, dict) else {}
    declared = config.get("server_command")
    if (isinstance(declared, list) and declared
            and all(isinstance(part, str) and part for part in declared)):
        return list(declared)
    return default_server_command(config.get("ecosystem", "npm"),
                                  config.get("package", ""),
                                  config.get("version", ""))


def _scan_remote(tool: dict, config: dict, scanned_at: str, *,
                 remote_headers: dict | None = None, argus_runner=None) -> ScanReport:
    findings: list[Finding] = []
    tools: list[str] = []
    listed: list[dict] = []
    url = config.get("url", "")
    if not isinstance(url, str) or not url.startswith("https://"):
        findings.append(_finding("remote-not-https", "high",
                                 "remote MCP phải dùng https — http bị chặn", "kite-connect"))
    if config.get("auth_secret") or config.get("token") or config.get("authorization"):
        findings.append(_finding("plaintext-secret", "high",
                                 "secret của remote MCP nằm plaintext trong config — phải lưu "
                                 "niêm phong qua write_secret", "kite-connect"))
    tools_listed = False
    if not findings:
        try:
            listed = list_tools_remote(url, remote_headers)
            tools = [t["name"] for t in listed]
            tools_listed = True
        except McpClientError as exc:
            findings.append(_finding("remote-probe-failed", "high",
                                     f"không probe được remote MCP: {exc}", "kite-connect"))
    label = "kite-connect-remote-probe"
    if listed:
        argus_findings, _ran = _argus_tools_findings(listed, runner=argus_runner)
        findings.extend(argus_findings)
        label += "+argus"
    verdict = decide_verdict(findings)
    return make_report(verdict, findings, label, "1.0",
                       scanned_at=scanned_at, tools=tools, tools_listed=tools_listed)


def _scan_skill_entry(tool: dict, config: dict, scanned_at: str, *,
                      state_dir: Path | None = None) -> ScanReport:
    path = config.get("path")
    scanner_name = config.get("scanner")
    if not isinstance(path, str) or not path.strip():
        return make_report("fail", [_finding("skill-missing", "high",
                                             "skill không có path hoặc path không còn tồn tại",
                                             "kite-connect")],
                           "kite-connect", "1.0", scanned_at=scanned_at)
    source = source_candidate(path, state_dir)
    try:
        exists = source.exists()
    except (OSError, ValueError):
        exists = False
    if not exists:
        return make_report("fail", [_finding("skill-missing", "high",
                                             "skill không có path hoặc path không còn tồn tại",
                                             "kite-connect")],
                           "kite-connect", "1.0", scanned_at=scanned_at)
    if system_source_path(path, state_dir):
        return make_report("fail", [_finding(
            "skill-missing", "high",
            f"path skill là thư mục hệ thống: {path!r} — khai thư mục chứa skill",
            "kite-connect")], "kite-connect", "1.0", scanned_at=scanned_at)
    if not isinstance(scanner_name, str) or not scanner_name:
        return make_report("fail", [_finding("skill-scanner-missing", "high",
                                             "chưa chọn skill scanner — worker (a) đang đánh giá; "
                                             "skill vẫn bị khóa", "kite-connect")],
                           "kite-connect", "1.0", scanned_at=scanned_at)
    try:
        report = scan_skill(source, scanner_name=scanner_name)
    except ScannerMissingError as exc:
        return make_report("fail", [_finding("skill-scanner-missing", "high", str(exc),
                                             "kite-connect")],
                           "kite-connect", "1.0", scanned_at=scanned_at)
    except ConnectError as exc:
        return make_report("fail", [_finding("skill-scanner-error", "high",
                                             f"skill scanner quét hỏng: {exc}",
                                             "kite-connect")],
                           "kite-connect", "1.0", scanned_at=scanned_at)
    report.scanned_at = scanned_at
    return report


def scan_tool(state_dir: Path, tool_id: str, *, collection: str = "mcp",
              now: float | None = None, **kwargs) -> ScanReport:
    """Scan one tool and persist the report: ``scans/<id>-<ts>.json`` + the tool's
    ``last_scan`` in the registry. The report on disk is the audit trail the owner
    reads before enabling.

    Concurrency: a scan takes seconds to minutes, so it never holds the
    registry lock while scanning — other cards stay creatable, editable
    and scannable meanwhile. It snapshots the tool, scans unlocked, then
    re-loads the registry fresh under the lock and merges only the scan
    outcome into the one scanned entry (by id). Saving the pre-scan
    snapshot instead silently dropped every registry change made during
    the scan (a card created mid-scan vanished with no notice)."""
    registry = load_registry(state_dir)
    found = find_tool(registry, collection, tool_id)
    if found is None:
        raise ConnectError(f"không có tool {tool_id!r} trong {collection}")
    # Scan a private copy: the scan mutates the tool dict (a package scan
    # records its lock on it), and nothing it does may leak into a
    # registry snapshot another writer is about to save.
    tool = copy.deepcopy(found)
    # Hash the code BEFORE scanning: the stamp must name the code the scan
    # actually covered. If the source changes mid-scan, the stamped hash
    # no longer matches the tree on disk and the enable gate stays closed
    # until a rescan — never the other way round.
    pre_scan_code_hash = tool_code_hash(tool, state_dir)
    report = scan_tool_config(tool, state_dir=state_dir, now=now, **kwargs)
    report.extra["code_hash"] = (tool_code_hash(tool, state_dir)
                                 if tool.get("kind") == "package"
                                 else pre_scan_code_hash)
    # Stamp the exact code this scan covered (see config_fingerprint): the enable
    # gate compares it against the current config, so an edit forces a rescan.
    scanned_fingerprint = config_fingerprint(tool)
    stamp = utcnow_iso(now).replace(":", "").replace("-", "").replace("T", "-")
    scans = scans_dir(state_dir)
    scans.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(scans / f"{tool_id}-{stamp}.json", report.to_dict())

    def merge_scan_result(fresh: dict) -> None:
        current = find_tool(fresh, collection, tool_id)
        if current is None:
            # Deleted while the scan ran: the delete wins. The report
            # file above stays as the audit trail, but the scan must not
            # resurrect a card the owner removed.
            return
        current["scan_fingerprint"] = scanned_fingerprint
        current["last_scan"] = report.to_dict()
        current["updated_at"] = utcnow_iso(now)
        if report.verdict != "pass" or config_fingerprint(current) != scanned_fingerprint:
            # The enable gate's invariant is "enabled ⇒ latest scan pass
            # on unchanged code": a rescan that lands warning (or covers
            # code the entry no longer runs, edited mid-scan) turns the
            # tool off here, so an enable applied while this scan was in
            # flight cannot leave it running on warned/unscanned code.
            # A passing scan never turns anything on by itself.
            current["enabled"] = False
        if config_fingerprint(current) != scanned_fingerprint:
            # The entry was edited mid-scan: this scan covered the old
            # code, not the current one. The stamped fingerprint already
            # keeps the enable gate closed until a rescan; the tool list
            # and package lock of the old code must not overwrite the
            # edited entry either.
            return
        if "lock" in tool:
            # A package scan records the lock it verified/created on the
            # scanned copy; carry it over only for the same code (the
            # fingerprint check above), never onto an edited spec.
            current["lock"] = copy.deepcopy(tool["lock"])
        if collection == "mcp" and report.tools_listed:
            # The card's tool count reads this list; without it every scanned MCP
            # showed "0 tool" even when tools/list returned tools. Replaced only
            # when tools/list actually answered (a successful listing of zero
            # tools still stores zero): when listing failed — server down,
            # container probe broken — the previous list stays, because the
            # server did not change just because this scan could not reach it.
            # Saved on fail too: a source-missing fail can still have listed
            # real tools.
            current["tools"] = list(report.tools)

    update_registry(state_dir, merge_scan_result)
    return report


def latest_scan(state_dir: Path, tool_id: str, *, collection: str = "mcp") -> dict | None:
    registry = load_registry(state_dir)
    tool = find_tool(registry, collection, tool_id)
    if tool is None:
        raise ConnectError(f"không có tool {tool_id!r} trong {collection}")
    last = tool.get("last_scan")
    return dict(last) if isinstance(last, dict) else None


def verify_tool_lock(tool: dict, *, registry_get: Callable[[str], dict] | None = None
                     ) -> tuple[bool, str]:
    """Re-check a package tool's lock against the live registry (limit 2: checked on
    every use — enable, and scan). Non-package tools have no lock to check."""
    if tool.get("kind") != "package":
        return True, "không phải package — không có lock"
    raw_config, raw_lock = tool.get("config", {}), tool.get("lock")
    config = raw_config if isinstance(raw_config, dict) else {}
    lock = raw_lock if isinstance(raw_lock, dict) else {}
    if not lock:
        return False, "package chưa có lock (chưa quét lần nào)"
    ecosystem = config.get("ecosystem", "npm")
    name, version = config.get("package", ""), config.get("version", "")
    if ecosystem not in ("npm", "pypi") or not isinstance(name, str) or not isinstance(version, str):
        return False, "spec package không đúng dạng — sửa lại package/version rồi quét lại"
    get = registry_get or _http_get_json
    try:
        if ecosystem == "npm":
            meta = npm_package_metadata(name, version, registry_get=get)
            ok = verify_lock_integrity(lock, meta["integrity_sha512"])
            return ok, ("lock khớp registry" if ok else
                        "lock KHÔNG khớp registry — package có thể đã bị thay (rug-pull)")
        meta = pypi_package_metadata(name, version, registry_get=get)
        stored = str(lock.get("integrity_sha256", "")).lower()
        ok = bool(stored) and hmac.compare_digest(
            stored.encode("utf-8", "surrogatepass"),
            meta["integrity_sha256"].lower().encode("utf-8", "surrogatepass"))
        return ok, ("lock khớp registry" if ok else
                    "lock KHÔNG khớp registry — package có thể đã bị thay (rug-pull)")
    except TRANSPORT_ERRORS as exc:
        return False, f"không kiểm được lock với registry — mạng/registry không tới được: {exc}"
    except ConnectError as exc:
        return False, f"không kiểm được lock với registry: {exc}"


# Fields of a tool that decide what code runs: a change to any of them means the
# last scan no longer covers the tool. The name is deliberately excluded (a rename
# changes no code), and so are secret VALUES (they live in sealed files, not the
# config). Env var NAMES are included: env decides what code runs too
# (LD_PRELOAD / PYTHONPATH / NODE_OPTIONS ...), so adding or removing a variable
# changes the fingerprint — while the sealed values never enter the hash. A
# value-only env edit is caught at the API layer (the PUT handler resets the
# scan when the merged env differs), since hashing values would put a
# brute-forceable digest of sealed secrets into the registry.
_SCANNED_CONFIG_KEYS = ("command", "path", "url", "package", "version", "ecosystem",
                        "registry", "server_command", "scanner")


def _env_key_names(tool: dict, config: dict) -> list[str]:
    names: set[str] = set()
    for home in (tool.get("env") if isinstance(tool, dict) else None, config.get("env")):
        if isinstance(home, dict):
            names.update(str(k) for k in home)
    return sorted(names)


def config_fingerprint(tool: dict) -> str:
    """A hash of the code a scan covers: the tool kind plus the scanned config
    fields, canonicalised (sorted keys). Two tools with the same fingerprint run
    the same code; any edit to a scanned field changes it."""
    raw_config = tool.get("config", {}) if isinstance(tool, dict) else {}
    config = raw_config if isinstance(raw_config, dict) else {}
    material: dict = {"kind": tool.get("kind") if isinstance(tool, dict) else None}
    for key in _SCANNED_CONFIG_KEYS:
        if key in config:
            material[key] = config[key]
    env_keys = _env_key_names(tool, config)
    if env_keys:
        material["env_keys"] = env_keys
    canonical = json.dumps(material, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def can_enable(tool: dict, *, registry_get: Callable[[str], dict] | None = None,
               state_dir: Path | None = None
               ) -> tuple[bool, str]:
    """The enable gate: last scan must be ``pass``, the scanned code must be
    unchanged since that scan (fingerprint, when one was stamped, plus the
    source-tree ``code_hash`` the scan stamped — editing a source file or
    deleting the source dir after a passing scan closes the gate until a
    rescan), and a package lock must verify. Anything else is refused with
    the reason, so the UI can show why."""
    if not isinstance(tool, dict):
        return False, "mục registry không đúng dạng — sửa lại mục rồi quét lại"
    last = tool.get("last_scan")
    if not isinstance(last, dict):
        last = {}
    if last.get("verdict") != "pass":
        return False, (f"chưa quét đạt (verdict hiện tại: {last.get('verdict', 'chưa quét')}) — "
                       "quét lại rồi mới bật")
    problem = _tool_config_problem(tool, state_dir)
    if problem:
        return False, problem
    stamped = tool.get("scan_fingerprint")
    if stamped is not None and stamped != config_fingerprint(tool):
        return False, ("mã đã đổi sau lần quét gần nhất (lệnh chạy/địa chỉ/phiên bản/mã "
                       "nguồn) — quét lại rồi mới bật")
    if code_hash_stale(tool, state_dir):
        return False, ("mã đã đổi sau lần quét gần nhất (nội dung mã nguồn đã đổi hoặc "
                       "thư mục mã nguồn không còn) — quét lại rồi mới bật")
    if tool.get("kind") == "package":
        ok, reason = verify_tool_lock(tool, registry_get=registry_get)
        if not ok:
            return False, reason
    return True, ""


# --------------------------------------------------------------------- merge into chat (owner_mcp_entries)

def remote_token_env_name(tool_id: str) -> str:
    safe = re.sub(r"[^A-Z0-9]", "_", str(tool_id).upper())
    return f"KITE_CONNECT_MCP_{safe}_TOKEN"


def remote_token_env(state_dir: Path, tool_id: str, sealer) -> dict:
    """The Authorization token for a remote MCP, read from its sealed file, as an
    environment mapping the chat launcher exports before starting OpenCode. The token
    never appears in opencode.json — the merged entry carries a ``${VAR}`` reference."""
    from .web.workers import read_secret

    if sealer is None:
        raise ConnectError("cần khóa web (sealer) để đọc token remote MCP đã niêm phong")
    return {remote_token_env_name(tool_id): read_secret(secret_path(state_dir, tool_id),
                                                       sealer=sealer)}


def owner_mcp_entries(env_id: str | None, state_dir: Path, *,
                      sealer=None, registry_get: Callable[[str], dict] | None = None) -> dict:
    """Enabled, scan-passing MCP entries for ``chat_files`` to merge into opencode.json.
    ``env_id`` is the per-environment key Gói 2 owns; until Gói 2 lands, ``None`` means
    the global registry (every enabled entry). A remote entry's Authorization header
    is a ``${KITE_CONNECT_MCP_<ID>_TOKEN}`` reference — never the plaintext token.
    Entries that fail any gate are skipped (chat setup must not break because one tool
    went stale); the enable/scan flow is where the owner sees the reason."""
    try:
        registry = load_registry(state_dir)
    except ConnectError:
        return {}
    entries: dict = {}
    for tool in registry.get("mcp", []):
        if not isinstance(tool, dict) or not tool.get("enabled"):
            continue
        last = tool.get("last_scan")
        if not isinstance(last, dict) or last.get("verdict") != "pass":
            continue
        stamped = tool.get("scan_fingerprint")
        if stamped is not None and stamped != config_fingerprint(tool):
            continue  # code changed after the passing scan — the enable gate
        # would refuse it too; chat setup must not merge stale code.
        if code_hash_stale(tool, state_dir):
            continue  # source content changed (or the source dir vanished)
            # after the passing scan — chat must not run unscanned code.
        raw_config = tool.get("config", {})
        config = raw_config if isinstance(raw_config, dict) else {}
        kind = tool.get("kind")
        if kind in ("local", "source"):
            command = config.get("command")
            if (not isinstance(command, list) or not command
                    or not all(isinstance(p, str) and p for p in command)):
                continue
            entries[tool["id"]] = {"type": "local", "command": list(command), "enabled": True}
        elif kind == "package":
            try:
                validate_package_spec(
                    config.get("ecosystem", "npm"), config.get("package", ""),
                    config.get("version", ""),
                    config.get("registry") or (
                        OFFICIAL_NPM_REGISTRY if config.get("ecosystem", "npm") == "npm"
                        else OFFICIAL_PYPI_REGISTRY))
            except ConnectError:
                continue
            if registry_get is not None:
                ok, _reason = verify_tool_lock(tool, registry_get=registry_get)
                if not ok:
                    continue
            elif not tool.get("lock"):
                continue
            # Real run time uses the same command the scan listed tools
            # with: the declared server_command (args included), not a
            # rebuilt default that would silently drop the owner's args.
            command = package_runtime_command(config)
            entries[tool["id"]] = {"type": "local", "command": command, "enabled": True}
        elif kind == "remote":
            url = config.get("url", "")
            if not isinstance(url, str) or not url.startswith("https://"):
                continue
            headers = {"Authorization": "Bearer ${" + remote_token_env_name(tool["id"]) + "}"}
            entries[tool["id"]] = {"type": "remote", "url": url, "headers": headers,
                                   "enabled": True}
    return entries
