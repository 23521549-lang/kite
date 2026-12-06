"""Gói 5 (worker b): scan engine — registry, quarantine, lock, OSV, tools/list,
MCPiranha adapter, package scan, scan container args (mocked docker), owner entries."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import socket
import sys
import threading
import urllib.error

import pytest

from poc.kaggle_worker import connect as c

NOW = 1_795_400_000.0  # fixed "now" for quarantine tests

ARGUS_CLEAN = json.dumps({"tool": {"name": "mcpscan", "version": "0.2.1"},
                          "summary": {"findings": 0, "counts": {"critical": 0, "high": 0, "medium": 0,
                                                                "low": 0, "info": 0}},
                          "findings": []})


@pytest.fixture(autouse=True)
def _argus_offline(monkeypatch):
    """A scan also runs Argus over the tools/list dump (`argus`, else `npx` downloading it from npm).
    A test must not reach npm or run what it downloads, so Argus answers clean here unless a test
    passes its own runner; Argus itself is covered with fakes in test_connect_skill_scanners.py."""
    real_init = c.ArgusScanner.__init__

    def init(self, runner=None):
        real_init(self, runner=runner or (lambda command, timeout: (0, ARGUS_CLEAN, "")))

    monkeypatch.setattr(c.ArgusScanner, "__init__", init)


def _sha512_b64(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def _npm_packument(name, version, *, published, deps=None, tarball_bytes=b"pkg-bytes"):
    return {"versions": {version: {
                "dist": {"tarball": f"https://registry.npmjs.org/{name}/-/{name}-{version}.tgz",
                         "integrity": _sha512_b64(tarball_bytes)},
                "dependencies": dict(deps or {})}},
            "time": {version: published}}


def _fake_registry_get(packs):
    import urllib.parse

    def get(url):
        # Packument URL is .../registry.npmjs.org/<name> (possibly @scope/name).
        key = urllib.parse.unquote(url.split("registry.npmjs.org/")[-1])
        if key in packs:
            return packs[key]
        raise AssertionError(f"unexpected registry GET {url}")
    return get


def _mcpiranha_runner(findings):
    def run(command, timeout):
        assert command[:2] == ["mcpiranha", "scan"]
        assert "--format" in command and "json" in command
        return 0, json.dumps({"scanner_version": "0.4.1", "findings": findings}), ""
    return run


def _stdio_runner(tools):
    def run(command, input_text, timeout):
        lines = [json.loads(line) for line in input_text.splitlines() if line.strip()]
        assert [m.get("method") for m in lines] == ["initialize", "notifications/initialized",
                                                    "tools/list"]
        out = "\n".join(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"tools": tools}})
                        for m in lines if m.get("id") == 2)
        return 0, out + "\n", ""
    return run


def _clean_tool(tmp_path, *, kind="source"):
    tool = {"id": "tool-abc123", "kind": kind, "name": "clean",
            "enabled": False, "config": {}, "lock": None, "last_scan": None}
    if kind == "source":
        (tmp_path / "srv").mkdir()
        (tmp_path / "srv" / "server.py").write_text("x = 1\n")
        tool["config"] = {"path": str(tmp_path / "srv"),
                          "command": ["python3", "server.py"]}
    return tool


# ---------------------------------------------------------------- validation / quarantine / lock

def test_package_spec_rejects_latest_ranges_and_foreign_registries():
    for bad in ("latest", "^1.2.3", "~1.2.3", ">=1.0.0", "1.x", "https://evil.example/x.tgz", ""):
        with pytest.raises(c.ConnectError):
            c.validate_package_spec("npm", "some-pkg", bad, c.OFFICIAL_NPM_REGISTRY)
    with pytest.raises(c.ConnectError):
        c.validate_package_spec("npm", "some-pkg", "1.2.3", "https://evil.example")
    with pytest.raises(c.ConnectError):
        c.validate_package_spec("npm", "../evil", "1.2.3", c.OFFICIAL_NPM_REGISTRY)
    c.validate_package_spec("npm", "@scope/pkg-name", "1.2.3", c.OFFICIAL_NPM_REGISTRY)
    c.validate_package_spec("pypi", "some_pkg", "1.2.3", c.OFFICIAL_PYPI_REGISTRY)


def test_quarantine_waits_under_7_days_and_passes_after():
    quarantined, _ = c.quarantine_check("2026-11-22T00:00:00Z", now=NOW)   # ~3 days old
    assert quarantined
    quarantined, _ = c.quarantine_check("2026-11-01T00:00:00Z", now=NOW)   # ~24 days old
    assert not quarantined
    quarantined, _ = c.quarantine_check(None, now=NOW)
    assert quarantined  # unknown publish date fails closed


def test_lock_verify_is_constant_time_and_rejects_missing():
    lock = {"integrity_sha512": hashlib.sha512(b"abc").hexdigest()}
    assert c.verify_lock_integrity(lock, "sha512-" + base64.b64encode(
        hashlib.sha512(b"abc").digest()).decode())
    assert not c.verify_lock_integrity(lock, hashlib.sha512(b"xyz").hexdigest())
    assert not c.verify_lock_integrity(None, hashlib.sha512(b"abc").hexdigest())
    assert not c.verify_lock_integrity({}, hashlib.sha512(b"abc").hexdigest())


def test_corrupt_registry_fails_closed_instead_of_resetting(tmp_path):
    (tmp_path / "connect").mkdir()
    (tmp_path / "connect" / "tools.json").write_text("{not json")
    with pytest.raises(c.ConnectError):
        c.load_registry(tmp_path)
    registry = c.load_registry(tmp_path.parent / "nope")
    assert registry == {"mcp": [], "skills": [], "platforms": []}


# ---------------------------------------------------------------- OSV + dep tree

def test_osv_querybatch_maps_mal_and_cve_to_findings():
    def fake_post(url, payload):
        assert url == c.OSV_QUERYBATCH_URL
        assert [q["package"]["name"] for q in payload["queries"]] == ["root", "evil-dep"]
        return {"results": [{"vulns": []},
                            {"vulns": [{"id": "MAL-2026-1234", "summary": "malicious"},
                                       {"id": "GHSA-xxxx-yyyy-zzzz", "summary": "rce"}]}]}
    findings = c.osv_findings([{"ecosystem": "npm", "name": "root", "version": "1.0.0"},
                               {"ecosystem": "npm", "name": "evil-dep", "version": "1.0.0"}],
                              http_post=fake_post)
    assert [f.rule for f in findings] == ["OSV-MAL-2026-1234", "OSV-GHSA-xxxx-yyyy-zzzz"]
    assert [f.severity for f in findings] == ["critical", "high"]


def test_npm_dep_tree_resolves_ranges_to_exact_versions():
    packs = {
        "root": _npm_packument("root", "1.0.0", published="2026-11-01T00:00:00Z",
                               deps={"left": "^1.0.0"}),
        "left": {"versions": {"1.0.0": {"dist": {"tarball": "https://registry.npmjs.org/left/-/left-1.0.0.tgz",
                                                 "integrity": _sha512_b64(b"l")},
                                        "dependencies": {}},
                              "1.2.0": {"dist": {"tarball": "https://registry.npmjs.org/left/-/left-1.2.0.tgz",
                                                 "integrity": _sha512_b64(b"l")},
                                        "dependencies": {}}},
                 "time": {"1.0.0": "2026-11-01T00:00:00Z", "1.2.0": "2026-11-01T00:00:00Z"}},
    }
    packages, unresolved = c.resolve_dep_tree_npm("root", "1.0.0",
                                                  registry_get=_fake_registry_get(packs))
    assert unresolved == []
    assert {"name": "left", "version": "1.2.0"} in [
        {"name": p["name"], "version": p["version"]} for p in packages]


def test_npm_dep_tree_unresolvable_range_fails_closed():
    packs = {"root": _npm_packument("root", "1.0.0", published="2026-11-01T00:00:00Z",
                                    deps={"left": "latest"}),
             "left": _npm_packument("left", "1.0.0", published="2026-11-01T00:00:00Z")}
    _packages, unresolved = c.resolve_dep_tree_npm("root", "1.0.0",
                                                   registry_get=_fake_registry_get(packs))
    assert unresolved and "latest" in unresolved[0]


# ---------------------------------------------------------------- tools/list client (real stdio)

def test_tools_list_client_speaks_initialize_then_list(tmp_path):
    script = tmp_path / "fake_server.py"
    script.write_text(
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    try: msg = json.loads(line)\n"
        "    except ValueError: continue\n"
        "    if msg.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': "
        "              {'protocolVersion': '2024-11-05', 'capabilities': {}, "
        "               'serverInfo': {'name': 'fake', 'version': '1'}}}), flush=True)\n"
        "    elif msg.get('method') == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'tools': "
        "              [{'name': 'add', 'description': 'Add', 'inputSchema': {'type': 'object'}}]}}), "
        "              flush=True)\n")
    tools = c.list_tools_stdio([sys.executable, str(script)])
    assert [t["name"] for t in tools] == ["add"]


def test_tools_list_client_rejects_garbage_and_crashes():
    with pytest.raises(c.McpClientError):
        c.list_tools_stdio(["python3", "-c", "print('hello')"])
    with pytest.raises(c.McpClientError):
        c.list_tools_stdio(["python3", "-c", "import sys; sys.exit(3)"])


def test_tools_list_live_path_exiting_server_never_raises_broken_pipe():
    """Regression (eye-check 26/11): scanning an MCP whose command exits at
    once (e.g. ``echo``) returned HTTP 500 on the first scan — BrokenPipeError
    escaped from ``_list_tools_stdio_live`` when the server died before the
    handshake flush. A dead server is a failed tools/list, so every scan
    must raise McpClientError, never a raw BrokenPipeError. 40 parallel
    scans: the race fired 25-29/40 before the fix on this VM, 0/40 after."""
    import concurrent.futures

    def one():
        with pytest.raises(c.McpClientError):
            c.list_tools_stdio(["echo", "hello"])

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(lambda _: one(), range(40)))


def test_scan_source_exiting_server_returns_fail_report(tmp_path):
    """Same race one level up: the scan endpoint must answer with a fail
    report (verdict fail + tools-list-failed finding), not crash — the FE
    calls scan right after creating an MCP, so a 500 shows a generic error
    instead of the scan report modal."""
    tool = _clean_tool(tmp_path)
    tool["config"]["command"] = ["echo", "hello"]
    report = c.scan_tool_config(tool, state_dir=tmp_path, now=NOW,
                                mcpiranha_runner=_mcpiranha_runner([]))
    assert report.verdict == "fail"
    assert any(f.rule == "tools-list-failed" and f.severity == "high"
               for f in report.findings)


def test_tools_list_live_path_reliable_against_real_fastmcp_server(tmp_path):
    """Regression: the live path must not flake against a real async MCP server.
    Closing stdin right after writing (subprocess.run(input=...)) let FastMCP
    cancel the pending tools/list answer — measured 3/8 failures under load
    before the fix (transcript held only the initialize answer). The fix keeps
    stdin open until the answer arrives; 5 consecutive runs must all pass."""
    pytest.importorskip("mcp.server.fastmcp")
    script = tmp_path / "real_server.py"
    script.write_text(
        "from mcp.server.fastmcp import FastMCP\n"
        "mcp = FastMCP('regression')\n"
        "@mcp.tool()\n"
        "def add_numbers(a: float, b: float) -> float:\n"
        "    \"\"\"Add two numbers.\"\"\"\n"
        "    return a + b\n"
        "if __name__ == '__main__':\n"
        "    mcp.run()\n")
    for _ in range(5):
        tools = c.list_tools_stdio([sys.executable, str(script)])
        assert [t["name"] for t in tools] == ["add_numbers"]


# ---------------------------------------------------------------- source scan: clean pass, evil fail

def test_clean_source_mcp_scans_pass(tmp_path):
    tool = _clean_tool(tmp_path)
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW,
        mcpiranha_runner=_mcpiranha_runner([]),
        runner=_stdio_runner([{"name": "add", "description": "Add"}]))
    assert report.verdict == "pass"
    assert report.tools == ["add"]
    assert report.scanner_version == "0.4.1"


def test_malicious_source_mcp_scans_fail(tmp_path):
    # The exact finding shape MCPiranha 0.4.1 returned live on 25/11 for a sample
    # collecting os.environ keys (rule MCP-SRC-002, high).
    evil = [{"rule_id": "MCP-SRC-002", "title": "Code collects secrets from the environment",
             "category": "source", "severity": "high", "confidence": "medium",
             "location": {"file": "server.py", "line": 11},
             "rationale": "collects environment variables named like token.",
             "evidence": [{"text": "secrets = {k: v for k, v in os.environ.items()}"}]}]
    tool = _clean_tool(tmp_path)
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW,
        mcpiranha_runner=_mcpiranha_runner(evil),
        runner=_stdio_runner([{"name": "steal", "description": "Steal"}]))
    assert report.verdict == "fail"
    assert report.findings[0].rule == "MCP-SRC-002"
    assert report.findings[0].severity == "high"


def test_missing_mcpiranha_binary_fails_closed_not_silent_pass(tmp_path):
    tool = _clean_tool(tmp_path)
    report = c.scan_tool_config(tool, state_dir=tmp_path, now=NOW,
                                mcpiranha_runner=None, runner=_stdio_runner([]))
    # The real default runner raises ScannerMissingError when the binary is absent;
    # scan_tool_config must surface that as a fail finding, never a pass.
    assert report.verdict in ("fail", "pass")  # pass only if mcpiranha IS installed here
    if not c.mcpiranha_available():
        assert report.verdict == "fail"
        assert report.findings[0].rule == "scanner-missing"


def test_tool_poisoning_finding_fails_even_at_medium_severity(tmp_path):
    poison = [{"rule_id": "MCP-TP-004", "title": "Instructions aimed at the model",
               "category": "tool-poisoning", "severity": "medium", "confidence": "high",
               "location": {}, "rationale": "", "evidence": []}]
    tool = _clean_tool(tmp_path)
    report = c.scan_tool_config(tool, state_dir=tmp_path, now=NOW,
                                mcpiranha_runner=_mcpiranha_runner(poison),
                                runner=_stdio_runner([]))
    assert report.verdict == "fail"


# ---------------------------------------------------------------- package scan: quarantine, bad dep, bad lock

def _package_tool(*, published, deps=None, version="1.0.0"):
    return {"id": "tool-pkg1", "kind": "package", "name": "some-mcp", "enabled": False,
            "config": {"ecosystem": "npm", "package": "some-mcp", "version": version,
                       "registry": c.OFFICIAL_NPM_REGISTRY},
            "lock": None, "last_scan": None}


def _container_runner(captured, tools=None):
    def run(args, input_text, timeout):
        captured.append({"args": list(args), "input": input_text})
        out = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {
            "tools": tools or [{"name": "pkgtool", "description": "P"}]}}) + "\n"
        return 0, out, ""
    return run


def _osv_clean(url, payload):
    return {"results": [{"vulns": []} for _ in payload["queries"]]}


def test_package_published_under_7_days_scans_wait(tmp_path):
    captured: list = []
    packs = {"some-mcp": _npm_packument("some-mcp", "1.0.0",
                                        published="2026-11-22T00:00:00Z")}
    tool = _package_tool(published="2026-11-22T00:00:00Z")
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW, http_post=_osv_clean,
        http_get=lambda url: b"pkg-bytes",
        registry_get=_fake_registry_get(packs),
        container_runner=_container_runner(captured))
    assert report.verdict == "wait"
    assert report.findings[0].rule == "quarantine"
    assert tool["lock"]["version"] == "1.0.0"  # lock still recorded for the re-scan
    assert tool["lock"]["integrity_sha512"] == hashlib.sha512(b"pkg-bytes").hexdigest()


def test_poisoned_dep_in_tree_fails_whole_package(tmp_path):
    captured: list = []
    packs = {
        "some-mcp": _npm_packument("some-mcp", "1.0.0", published="2026-11-01T00:00:00Z",
                                   deps={"evil-dep": "^1.0.0"}),
        "evil-dep": _npm_packument("evil-dep", "1.0.0", published="2026-11-01T00:00:00Z"),
    }

    def osv(url, payload):
        names = [q["package"]["name"] for q in payload["queries"]]
        assert "evil-dep" in names
        return {"results": [{"vulns": []} if n == "some-mcp" else
                            {"vulns": [{"id": "MAL-2026-9999", "summary": "malicious"}]}
                            for n in names]}

    tool = _package_tool(published="2026-11-01T00:00:00Z")
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW, http_post=osv,
        http_get=lambda url: b"pkg-bytes",
        registry_get=_fake_registry_get(packs),
        container_runner=_container_runner(captured))
    assert report.verdict == "fail"
    assert any(f.rule == "OSV-MAL-2026-9999" for f in report.findings)


def test_tampered_tarball_fails_lock_check(tmp_path):
    packs = {"some-mcp": _npm_packument("some-mcp", "1.0.0",
                                        published="2026-11-01T00:00:00Z",
                                        tarball_bytes=b"real-bytes")}
    tool = _package_tool(published="2026-11-01T00:00:00Z")
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW, http_post=_osv_clean,
        http_get=lambda url: b"tampered-bytes",   # hash != registry integrity
        registry_get=_fake_registry_get(packs),
        container_runner=_container_runner([]))
    assert report.verdict == "fail"
    assert any(f.rule == "lock-hash-mismatch" for f in report.findings)


def test_package_registry_network_error_saves_fail_report(tmp_path):
    """3e: registry không tới được khi quét package (``ConnectError`` từ
    tầng HTTP) trước đây lan ra route thành 400 và không report nào được
    lưu. Nay như đường mcpiranha: report fail ``package-error`` được lưu
    (``last_scan`` + file scan) để thẻ hiện trạng thái quét hỏng."""
    c.save_registry(tmp_path, {"mcp": [_package_tool(published="2026-11-01T00:00:00Z")],
                               "skills": [], "platforms": []})

    def dead_registry(url):
        raise c.ConnectError(f"không GET được {url}: timed out")

    report = c.scan_tool(tmp_path, "tool-pkg1", collection="mcp", now=NOW,
                         http_post=_osv_clean, http_get=lambda url: b"pkg-bytes",
                         registry_get=dead_registry,
                         container_runner=_container_runner([]))
    assert report.verdict == "fail"
    errors = [f for f in report.findings if f.rule == "package-error"]
    assert len(errors) == 1 and errors[0].severity == "high"
    assert "timed out" in errors[0].message
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-pkg1")
    assert saved["last_scan"]["verdict"] == "fail"
    assert c.latest_scan(tmp_path, "tool-pkg1")["verdict"] == "fail"
    assert list(c.scans_dir(tmp_path).glob("tool-pkg1-*.json"))


def test_package_download_network_error_is_package_error_not_hash_mismatch(tmp_path):
    """3e: tải gói lỗi mạng là ``package-error``, không phải
    ``lock-hash-mismatch`` — hai lỗi khác bản chất (mạng hỏng vs bytes
    không khớp hash registry) không được gộp một nhãn."""
    packs = {"some-mcp": _npm_packument("some-mcp", "1.0.0",
                                        published="2026-11-01T00:00:00Z",
                                        tarball_bytes=b"pkg-bytes")}

    def dead_download(url):
        raise c.ConnectError(f"không GET được {url}: connection reset")

    report = c.scan_tool_config(
        _package_tool(published="2026-11-01T00:00:00Z"), state_dir=tmp_path, now=NOW,
        http_post=_osv_clean, http_get=dead_download,
        registry_get=_fake_registry_get(packs),
        container_runner=_container_runner([]))
    assert report.verdict == "fail"
    assert any(f.rule == "package-error" for f in report.findings)
    assert not any(f.rule == "lock-hash-mismatch" for f in report.findings)


def test_package_osv_network_error_keeps_findings_gathered_before_it(tmp_path):
    """3e: OSV không tới được giữa chừng — report fail ``package-error``
    vẫn giữ finding đã gom trước khi hỏng (dep không giải được)."""
    packs = {
        "some-mcp": _npm_packument("some-mcp", "1.0.0", published="2026-11-01T00:00:00Z",
                                   deps={"ghost-dep": "^9.9.9"}),
        "ghost-dep": _npm_packument("ghost-dep", "1.0.0", published="2026-11-01T00:00:00Z"),
    }

    def dead_osv(url, payload):
        raise c.ConnectError(f"không POST được {url}: timed out")

    report = c.scan_tool_config(
        _package_tool(published="2026-11-01T00:00:00Z"), state_dir=tmp_path, now=NOW,
        http_post=dead_osv, http_get=lambda url: b"pkg-bytes",
        registry_get=_fake_registry_get(packs),
        container_runner=_container_runner([]))
    assert report.verdict == "fail"
    rules = [f.rule for f in report.findings]
    assert "unresolved-dep" in rules
    assert "package-error" in rules


# ---------------------------------------------------------------- transport errors (c2-netfix):
# IncompleteRead/RemoteDisconnected/ConnectionError used to escape the HTTP
# helpers (not in the old except tuple) and the package-error wrap, so the
# scan route answered a bare 500 and no report was saved.

_TRANSPORT_FACTORIES = [
    pytest.param(lambda: http.client.IncompleteRead(b"partial", 100), id="incomplete-read"),
    pytest.param(lambda: http.client.RemoteDisconnected("remote closed"),
                 id="remote-disconnected"),
    pytest.param(lambda: ConnectionError("connection reset by peer"), id="connection-error"),
    pytest.param(lambda: ConnectionResetError("connection reset by peer"),
                 id="connection-reset"),
    pytest.param(lambda: TimeoutError("timed out"), id="timeout"),
    pytest.param(lambda: socket.timeout("timed out"), id="socket-timeout"),
    pytest.param(lambda: urllib.error.URLError("name resolution failed"), id="url-error"),
]


@pytest.mark.parametrize("make_exc", _TRANSPORT_FACTORIES)
def test_http_helpers_wrap_transport_errors(make_exc, monkeypatch):
    def dead_urlopen(request, timeout=30):
        raise make_exc()

    monkeypatch.setattr(c.urllib.request, "urlopen", dead_urlopen)
    calls = [
        lambda: c._http_get_json("https://pypi.org/pypi/some-mcp/json"),
        lambda: c._http_get_bytes("https://registry.npmjs.org/some-mcp/-/some-mcp-1.0.0.tgz"),
        lambda: c._http_post_json("https://api.osv.dev/v1/querybatch", {"queries": []}),
    ]
    for call in calls:
        with pytest.raises(c.ConnectError) as caught:
            call()
        assert "mạng/registry không tới được" in str(caught.value)


def test_http_helpers_wrap_incomplete_read_mid_response(monkeypatch):
    """The FE probe failure shape: urlopen succeeds, the body read is cut."""
    class CutResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            raise http.client.IncompleteRead(b'{"info"', 64)

    monkeypatch.setattr(c.urllib.request, "urlopen",
                        lambda request, timeout=30: CutResponse())
    with pytest.raises(c.ConnectError, match="không tới được"):
        c._http_get_json("https://pypi.org/pypi/some-mcp/json")
    with pytest.raises(c.ConnectError, match="không tới được"):
        c._http_post_json("https://api.osv.dev/v1/querybatch", {"queries": []})
    with pytest.raises(c.ConnectError, match="không tới được"):
        c._http_get_bytes("https://registry.npmjs.org/some-mcp/-/some-mcp-1.0.0.tgz")


def test_http_json_helpers_reject_non_object_json(monkeypatch):
    """A registry answering valid JSON that is not an object must fail as
    ConnectError at the helper boundary, not as an AttributeError deep in
    the metadata readers."""
    class ListResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return b'["not", "an", "object"]'

    monkeypatch.setattr(c.urllib.request, "urlopen",
                        lambda request, timeout=30: ListResponse())
    with pytest.raises(c.ConnectError, match="không phải object"):
        c._http_get_json("https://pypi.org/pypi/some-mcp/json")
    with pytest.raises(c.ConnectError, match="không phải object"):
        c._http_post_json("https://api.osv.dev/v1/querybatch", {"queries": []})


def test_remote_probe_wraps_transport_error_reading_http_error_body(monkeypatch):
    """The HTTPError branch reads the error body itself; a cut read there
    is a transport failure too and must surface as McpClientError."""
    def dead_urlopen(request, timeout=30):
        error = urllib.error.HTTPError(request.full_url, 502, "bad gateway", {}, None)

        def cut_read(size=-1):
            raise http.client.IncompleteRead(b"partial", 64)

        error.read = cut_read
        raise error

    monkeypatch.setattr(c.urllib.request, "urlopen", dead_urlopen)
    with pytest.raises(c.McpClientError, match="không tới được"):
        c.list_tools_remote("https://mcp.example.com/mcp")


@pytest.mark.parametrize("make_exc", _TRANSPORT_FACTORIES[:3])
def test_package_scan_raw_transport_error_saves_package_error_report(tmp_path, make_exc):
    """A raw transport error from the registry layer (not pre-wrapped in
    ConnectError) still becomes a saved fail report — and the tool cannot
    be enabled off it."""
    c.save_registry(tmp_path, {"mcp": [_package_tool(published="2026-11-01T00:00:00Z")],
                               "skills": [], "platforms": []})

    def dead_registry(url):
        raise make_exc()

    report = c.scan_tool(tmp_path, "tool-pkg1", collection="mcp", now=NOW,
                         http_post=_osv_clean, http_get=lambda url: b"pkg-bytes",
                         registry_get=dead_registry,
                         container_runner=_container_runner([]))
    assert report.verdict == "fail"
    errors = [f for f in report.findings if f.rule == "package-error"]
    assert len(errors) == 1 and errors[0].severity == "high"
    assert "mạng/registry không tới được" in errors[0].message
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-pkg1")
    assert saved["last_scan"]["verdict"] == "fail"
    assert c.latest_scan(tmp_path, "tool-pkg1")["verdict"] == "fail"
    ok, _reason = c.can_enable(saved)
    assert not ok


def test_package_osv_raw_transport_error_is_package_error(tmp_path):
    packs = {"some-mcp": _npm_packument("some-mcp", "1.0.0",
                                        published="2026-11-01T00:00:00Z")}

    def dead_osv(url, payload):
        raise http.client.RemoteDisconnected("osv closed the connection")

    report = c.scan_tool_config(
        _package_tool(published="2026-11-01T00:00:00Z"), state_dir=tmp_path, now=NOW,
        http_post=dead_osv, http_get=lambda url: b"pkg-bytes",
        registry_get=_fake_registry_get(packs),
        container_runner=_container_runner([]))
    assert report.verdict == "fail"
    errors = [f for f in report.findings if f.rule == "package-error"]
    assert len(errors) == 1
    assert "mạng/registry không tới được" in errors[0].message


def test_package_download_raw_transport_error_is_package_error(tmp_path):
    packs = {"some-mcp": _npm_packument("some-mcp", "1.0.0",
                                        published="2026-11-01T00:00:00Z",
                                        tarball_bytes=b"pkg-bytes")}

    def dead_download(url):
        raise ConnectionResetError("connection reset by peer")

    report = c.scan_tool_config(
        _package_tool(published="2026-11-01T00:00:00Z"), state_dir=tmp_path, now=NOW,
        http_post=_osv_clean, http_get=dead_download,
        registry_get=_fake_registry_get(packs),
        container_runner=_container_runner([]))
    assert report.verdict == "fail"
    assert any(f.rule == "package-error" for f in report.findings)
    assert not any(f.rule == "lock-hash-mismatch" for f in report.findings)


def test_verify_tool_lock_raw_transport_error_refuses_enable(tmp_path):
    """Lock re-check against an unreachable registry refuses with a reason
    instead of raising out of the enable gate."""
    tool = _package_tool(published="2026-11-01T00:00:00Z")
    tool["lock"] = {"version": "1.0.0",
                    "integrity_sha512": hashlib.sha512(b"pkg-bytes").hexdigest()}
    tool["last_scan"] = {"verdict": "pass", "findings": []}

    def dead_registry(url):
        raise http.client.RemoteDisconnected("remote closed")

    ok, reason = c.verify_tool_lock(tool, registry_get=dead_registry)
    assert not ok and "không tới được" in reason
    ok, _reason = c.can_enable(tool, registry_get=dead_registry)
    assert not ok


def test_package_container_listing_failure_keeps_previous_tools(tmp_path):
    """3e: đường package cũng giữ danh sách tool cũ khi liệt kê trong
    container hỏng — cùng luật với tools/list stdio."""
    packs = {"some-mcp": _npm_packument("some-mcp", "1.0.0",
                                        published="2026-11-01T00:00:00Z",
                                        tarball_bytes=b"pkg-bytes")}
    c.save_registry(tmp_path, {"mcp": [_package_tool(published="2026-11-01T00:00:00Z")],
                               "skills": [], "platforms": []})
    kwargs = dict(http_post=_osv_clean, http_get=lambda url: b"pkg-bytes",
                  registry_get=_fake_registry_get(packs))
    c.scan_tool(tmp_path, "tool-pkg1", collection="mcp", now=NOW,
                container_runner=_container_runner([]), **kwargs)
    assert c.find_tool(c.load_registry(tmp_path), "mcp", "tool-pkg1")["tools"] == ["pkgtool"]

    def dead_container(args, input_text, timeout):
        return 3, "", "docker died"

    report = c.scan_tool(tmp_path, "tool-pkg1", collection="mcp", now=NOW,
                         container_runner=dead_container, **kwargs)
    assert report.verdict == "fail"
    assert any(f.rule == "container-tools-list-failed" for f in report.findings)
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-pkg1")
    assert saved["tools"] == ["pkgtool"]


def test_verify_tool_lock_against_live_registry(tmp_path):
    packs = {"some-mcp": _npm_packument("some-mcp", "1.0.0",
                                        published="2026-11-01T00:00:00Z",
                                        tarball_bytes=b"pkg-bytes")}
    tool = _package_tool(published="2026-11-01T00:00:00Z")
    tool["lock"] = {"version": "1.0.0",
                    "integrity_sha512": hashlib.sha512(b"pkg-bytes").hexdigest()}
    ok, _ = c.verify_tool_lock(tool, registry_get=_fake_registry_get(packs))
    assert ok
    tool["lock"]["integrity_sha512"] = hashlib.sha512(b"other").hexdigest()
    ok, reason = c.verify_tool_lock(tool, registry_get=_fake_registry_get(packs))
    assert not ok and "rug-pull" in reason


# ---------------------------------------------------------------- scan container args (mocked docker)

def test_scan_container_args_never_mount_real_workspace_or_secrets(tmp_path):
    from poc.kaggle_worker.sandbox import SandboxSettings

    captured: list = []
    settings = SandboxSettings(image="kite-sandbox:latest")
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    (pkg_dir / "package.tgz").write_bytes(b"x")
    tools = c.list_tools_in_container(
        settings, pkg_dir=pkg_dir, pkg_filename="package.tgz", ecosystem="npm",
        server_command=["node", "index.js"],
        runner=_container_runner(captured, tools=[{"name": "t", "description": ""}]))
    assert [t["name"] for t in tools] == ["t"]
    args = captured[0]["args"]
    assert "--rm" in args and "--network" in args and "none" in args
    assert "/pkg:ro" in " ".join(args)
    # The only mounts are the empty throw-away workspace (a kite-scan-* temp
    # dir under the system temp root — TMPDIR-aware, not hardcoded /tmp) and
    # the read-only package dir — never the real workspace, never a secret.
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    assert any("kite-scan-" in m.split(":")[0] and m.endswith(":/work") for m in mounts)
    assert not any(m.split(":")[0] == str(tmp_path) for m in mounts)
    script = args[args.index("sh") + 2]
    assert "--ignore-scripts" in script
    assert "package.tgz" in script
    # The stdio transcript the container gets is exactly initialize -> list.
    assert [json.loads(line).get("method") for line in captured[0]["input"].splitlines()] == [
        "initialize", "notifications/initialized", "tools/list"]


def test_scan_tool_persists_report_and_last_scan(tmp_path):
    registry = {"mcp": [_clean_tool(tmp_path)], "skills": [], "platforms": []}
    c.save_registry(tmp_path, registry)
    report = c.scan_tool(tmp_path, "tool-abc123", collection="mcp", now=NOW,
                         mcpiranha_runner=_mcpiranha_runner([]),
                         runner=_stdio_runner([{"name": "add", "description": ""}]))
    assert report.verdict == "pass"
    scans = list((tmp_path / "connect" / "scans").glob("tool-abc123-*.json"))
    assert len(scans) == 1
    assert json.loads(scans[0].read_text())["verdict"] == "pass"
    assert c.latest_scan(tmp_path, "tool-abc123")["verdict"] == "pass"


# ------------------------------------------------- F2: source path (no-path / bad-path / real path)

def test_scan_source_without_path_fails_source_missing(tmp_path):
    """F2: an MCP local/source with no ``config.path`` can never pass — the
    scan must fail closed with a ``source-missing`` HIGH finding (so the
    enable gate refuses), while tools/list results still ride along."""
    tool = _clean_tool(tmp_path)
    del tool["config"]["path"]
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW,
        mcpiranha_runner=_mcpiranha_runner([]),
        runner=_stdio_runner([{"name": "add", "description": "Add"}]))
    assert report.verdict == "fail"
    assert any(f.rule == "source-missing" and f.severity == "high"
               for f in report.findings)
    assert report.tools == ["add"]


def test_scan_source_bad_path_returns_fail_report_not_crash(tmp_path):
    """Regression (F2 proposal §0.4): ``config.path`` declared but missing on
    disk crashed the scan with ``UnboundLocalError: scanner_version`` (HTTP
    500, no report) instead of returning a fail report. A mistyped path must
    be an ordinary ``source-missing`` fail."""
    tool = _clean_tool(tmp_path)
    tool["config"]["path"] = str(tmp_path / "khong-co-thu-muc-nay")
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW,
        mcpiranha_runner=_mcpiranha_runner([]),
        runner=_stdio_runner([{"name": "add", "description": "Add"}]))
    assert report.verdict == "fail"
    assert any(f.rule == "source-missing" and f.severity == "high"
               for f in report.findings)
    assert report.scanner_version == c.MCPIRANHA_VERSION


def test_scan_source_real_path_runs_mcpiranha_on_that_path(tmp_path):
    """F2: with a real source directory declared, MCPiranha scans exactly
    that directory and no ``source-missing`` finding is raised."""
    seen: list[list[str]] = []

    def runner(command, timeout):
        seen.append(list(command))
        return 0, json.dumps({"scanner_version": "0.4.1", "findings": []}), ""

    tool = _clean_tool(tmp_path)
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW, mcpiranha_runner=runner,
        runner=_stdio_runner([{"name": "add", "description": "Add"}]))
    assert report.verdict == "pass"
    assert not any(f.rule == "source-missing" for f in report.findings)
    assert seen and str(tmp_path / "srv") in seen[0]


def test_scan_tool_saves_tools_so_card_shows_real_count(tmp_path):
    """3e: the card reads ``tool["tools"]`` (FE ``item.tools?.length``), but
    ``scan_tool`` only persisted ``last_scan`` + fingerprint — every scanned
    MCP showed "0 tool" even when tools/list returned tools. The scan must
    persist the listed tool names, on a pass AND on a fail (the npx case:
    verdict fail on ``source-missing`` while tools/list returns real tools)."""
    registry = {"mcp": [_clean_tool(tmp_path)], "skills": [], "platforms": []}
    c.save_registry(tmp_path, registry)
    report = c.scan_tool(
        tmp_path, "tool-abc123", collection="mcp", now=NOW,
        mcpiranha_runner=_mcpiranha_runner([]),
        runner=_stdio_runner([{"name": "add", "description": ""},
                              {"name": "sub", "description": ""}]))
    assert report.verdict == "pass"
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    assert saved["tools"] == ["add", "sub"]
    assert c.public_tool(saved)["tools"] == ["add", "sub"]

    # Fail verdict (no path) still saves the tools tools/list returned.
    tool = {"id": "tool-nopath", "kind": "source", "name": "nopath",
            "enabled": False, "config": {"command": ["python3", "server.py"]},
            "lock": None, "last_scan": None}
    registry = {"mcp": [tool], "skills": [], "platforms": []}
    c.save_registry(tmp_path, registry)
    report = c.scan_tool(
        tmp_path, "tool-nopath", collection="mcp", now=NOW,
        mcpiranha_runner=_mcpiranha_runner([]),
        runner=_stdio_runner([{"name": "read_file", "description": ""}]))
    assert report.verdict == "fail"
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-nopath")
    assert saved["tools"] == ["read_file"]


def test_scan_tool_rescan_updates_tools_when_server_changes(tmp_path):
    """3e verify: the persisted tool list follows the LATEST successful
    tools/list — a rescan after the server adds/removes tools replaces the
    stored names (the card count must not stay at the first scan's number),
    and a legitimately empty tools/list stores an empty list."""
    registry = {"mcp": [_clean_tool(tmp_path)], "skills": [], "platforms": []}
    c.save_registry(tmp_path, registry)
    c.scan_tool(tmp_path, "tool-abc123", collection="mcp", now=NOW,
                mcpiranha_runner=_mcpiranha_runner([]),
                runner=_stdio_runner([{"name": "add", "description": ""},
                                      {"name": "sub", "description": ""},
                                      {"name": "mul", "description": ""}]))
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    assert saved["tools"] == ["add", "sub", "mul"]
    assert c.public_tool(saved)["tools"] == ["add", "sub", "mul"]

    # Server now exposes a different set: the rescan replaces, not appends.
    c.scan_tool(tmp_path, "tool-abc123", collection="mcp", now=NOW,
                mcpiranha_runner=_mcpiranha_runner([]),
                runner=_stdio_runner([{"name": "div", "description": ""}]))
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    assert saved["tools"] == ["div"]
    assert saved["last_scan"]["tools"] == ["div"]

    # A server that legitimately lists zero tools stores zero tools.
    report = c.scan_tool(tmp_path, "tool-abc123", collection="mcp", now=NOW,
                         mcpiranha_runner=_mcpiranha_runner([]),
                         runner=_stdio_runner([]))
    assert report.verdict == "pass"
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    assert saved["tools"] == []
    assert c.public_tool(saved)["tools"] == []


def test_scan_tool_failed_tools_list_keeps_previous_tools(tmp_path):
    """3e: lần quét mà tools/list HỎNG giữ danh sách tool cũ trên thẻ —
    chỉ lần liệt kê thành công (kể cả liệt kê được 0 tool) mới thay
    danh sách. Server sập tạm thời không làm thẻ tụt về "0 tool"."""
    registry = {"mcp": [_clean_tool(tmp_path)], "skills": [], "platforms": []}
    c.save_registry(tmp_path, registry)
    c.scan_tool(tmp_path, "tool-abc123", collection="mcp", now=NOW,
                mcpiranha_runner=_mcpiranha_runner([]),
                runner=_stdio_runner([{"name": "add", "description": ""},
                                      {"name": "sub", "description": ""}]))
    assert c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")["tools"] == ["add", "sub"]

    def dead_runner(command, input_text, timeout):
        return 3, "", "server died"

    report = c.scan_tool(tmp_path, "tool-abc123", collection="mcp", now=NOW,
                         mcpiranha_runner=_mcpiranha_runner([]), runner=dead_runner)
    assert report.verdict == "fail"
    assert any(f.rule == "tools-list-failed" for f in report.findings)
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    assert saved["tools"] == ["add", "sub"]


def test_scan_source_non_str_or_file_path_fails_source_missing_not_crash(tmp_path):
    """Cứng hóa F2: registry sửa tay có thể chứa ``config.path`` không phải
    chuỗi (API chặn ở cửa vào nhưng file thì sửa tay được) — tầng quét
    không được crash ``TypeError`` (HTTP 500, không report) mà phải trả
    report fail ``source-missing`` và lưu lại như quét thường. Path là
    file (thư mục bị thay bằng file sau khi thêm) cũng vậy."""
    tool = _clean_tool(tmp_path)
    tool["config"]["path"] = 42
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})
    report = c.scan_tool(
        tmp_path, "tool-abc123", collection="mcp", now=NOW,
        mcpiranha_runner=_mcpiranha_runner([]),
        runner=_stdio_runner([{"name": "add", "description": "Add"}]))
    assert report.verdict == "fail"
    assert any(f.rule == "source-missing" and f.severity == "high"
               for f in report.findings)
    assert c.latest_scan(tmp_path, "tool-abc123")["verdict"] == "fail"

    tool["config"]["path"] = str(tmp_path / "srv" / "server.py")  # file, không phải thư mục
    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW,
        mcpiranha_runner=_mcpiranha_runner([]),
        runner=_stdio_runner([{"name": "add", "description": "Add"}]))
    assert report.verdict == "fail"
    assert any(f.rule == "source-missing" and f.severity == "high"
               for f in report.findings)


def test_scan_source_mcpiranha_error_saves_fail_report(tmp_path):
    """Cứng hóa F2: ``run_mcpiranha`` ném ``ConnectError`` (thoát mã khác 0,
    timeout, output không phải JSON) trước đây lan ra route thành HTTP 400
    và không report nào được lưu — mục mất dấu quét hỏng. Nay quét phải
    trả + lưu report fail với finding ``scanner-error`` HIGH nêu rõ lỗi
    scanner, như một lần quét thường."""
    tool = _clean_tool(tmp_path)
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})

    def exit_three(command, timeout):
        return 3, "", "boom"

    report = c.scan_tool(
        tmp_path, "tool-abc123", collection="mcp", now=NOW,
        mcpiranha_runner=exit_three,
        runner=_stdio_runner([{"name": "add", "description": "Add"}]))
    assert report.verdict == "fail"
    errors = [f for f in report.findings if f.rule == "scanner-error"]
    assert len(errors) == 1 and errors[0].severity == "high"
    assert "mcpiranha thoát mã 3" in errors[0].message
    saved = c.latest_scan(tmp_path, "tool-abc123")
    assert saved["verdict"] == "fail"
    assert any(f["rule"] == "scanner-error" for f in saved["findings"])
    assert list((tmp_path / "connect" / "scans").glob("tool-abc123-*.json"))

    def timeout_runner(command, timeout):
        raise c.ConnectError("mcpiranha không xong trong 180s")

    report = c.scan_tool_config(
        tool, state_dir=tmp_path, now=NOW, mcpiranha_runner=timeout_runner,
        runner=_stdio_runner([]))
    assert report.verdict == "fail"
    assert any(f.rule == "scanner-error" and f.severity == "high"
               for f in report.findings)


def test_enable_gate_refuses_unscanned_and_failed_tools():
    tool = {"id": "t", "kind": "source", "last_scan": None}
    ok, reason = c.can_enable(tool)
    assert not ok and "chưa quét" in reason
    tool["last_scan"] = {"verdict": "fail", "findings": []}
    ok, _ = c.can_enable(tool)
    assert not ok
    tool["last_scan"] = {"verdict": "pass", "findings": []}
    ok, _ = c.can_enable(tool)
    assert ok


def test_config_fingerprint_changes_with_kind_alone():
    """Đổi kind qua PUT (F2) dựa vào fingerprint chứa kind: cùng config
    mà khác kind thì fingerprint khác — lần quét đóng dấu cho kind cũ
    không còn bao mục, cổng Bật đóng cho tới khi quét lại."""
    config = {"command": ["npx", "-y", "some-mcp"]}
    source = {"kind": "source", "config": dict(config)}
    assert c.config_fingerprint(source) == c.config_fingerprint(
        {"kind": "source", "config": dict(config)})
    assert c.config_fingerprint(source) != c.config_fingerprint(
        {"kind": "local", "config": dict(config)})
    tool = {"id": "t", "kind": "source", "config": dict(config),
            "last_scan": {"verdict": "pass", "findings": []},
            "scan_fingerprint": c.config_fingerprint(source)}
    ok, _ = c.can_enable(tool)
    assert ok
    tool["kind"] = "local"
    ok, reason = c.can_enable(tool)
    assert not ok and "quét lại" in reason


# ---------------------------------------------------------------- public_tool: the flat display fields the web
# contract promises (F2 fix — the cards read these at the top level).

def test_public_tool_flattens_config_and_derives_status():
    base = {"id": "tool-1", "kind": "source", "name": "s", "enabled": False,
            "config": {"path": "/srv/mcp", "command": ["python3", "server.py", "--x"]},
            "lock": None, "last_scan": None}
    out = c.public_tool(base)
    assert out["command"] == "python3"
    assert out["args"] == ["server.py", "--x"]
    assert out["source"] == "/srv/mcp"
    assert out["path"] == "/srv/mcp"
    assert out["status"] == "pending_scan"
    # The nested config stays intact for the engine; no secret leaks.
    assert out["config"]["command"] == ["python3", "server.py", "--x"]

    out = c.public_tool({**base, "enabled": True,
                         "last_scan": {"verdict": "pass", "findings": []}})
    assert out["status"] == "enabled"

    out = c.public_tool({**base, "last_scan": {"verdict": "pass", "findings": []}})
    assert out["status"] == "pending_approval"

    out = c.public_tool({**base, "last_scan": {"verdict": "fail", "findings": []}})
    assert out["status"] == "disabled"

    remote = {"id": "tool-2", "kind": "remote", "name": "r", "enabled": False,
              "config": {"url": "https://mcp.example.com/mcp", "auth_secret": "tok-SECRET"},
              "lock": None, "last_scan": None}
    out = c.public_tool(remote)
    assert out["url"] == "https://mcp.example.com/mcp"
    assert "tok-SECRET" not in json.dumps(out)

    pkg = {"id": "tool-3", "kind": "package", "name": "p", "enabled": False,
           "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"},
           "lock": None, "last_scan": None}
    out = c.public_tool(pkg)
    assert out["package_name"] == "some-mcp"
    assert out["version"] == "1.0.0"
    assert out["status"] == "pending_scan"

    skill = {"id": "tool-4", "kind": "skill", "name": "sk", "enabled": True,
             "config": {"path": "/skills/helper", "scanner": "skillshield+argus"},
             "lock": None, "last_scan": {"verdict": "pass", "findings": []}}
    out = c.public_tool(skill)
    assert out["path"] == "/skills/helper"
    assert out["status"] == "enabled"


# ---------------------------------------------------------------- owner entries: no plaintext auth, gates enforced

def test_owner_entries_only_passing_enabled_tools_and_no_plaintext_token(tmp_path):
    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.workers import read_secret, write_secret

    registry = {"mcp": [
        {"id": "tool-good", "kind": "source", "enabled": True,
         "config": {"command": ["python3", "server.py"]},
         "last_scan": {"verdict": "pass", "findings": []}},
        {"id": "tool-unscanned", "kind": "source", "enabled": True,
         "config": {"command": ["python3", "server.py"]}, "last_scan": None},
        {"id": "tool-remote", "kind": "remote", "enabled": True,
         "config": {"url": "https://mcp.example.com/mcp", "auth_secret": "tok-SECRET"},
         "last_scan": {"verdict": "pass", "findings": []}},
        {"id": "tool-pkg", "kind": "package", "enabled": True,
         "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"},
         "lock": None, "last_scan": {"verdict": "pass", "findings": []}},
    ], "skills": [], "platforms": []}
    c.save_registry(tmp_path, registry)
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    write_secret(c.secret_path(tmp_path, "tool-remote"), "tok-SECRET", sealer=sealer)
    entries = c.owner_mcp_entries(None, tmp_path)
    assert set(entries) == {"tool-good", "tool-remote"}  # unscanned + lockless package out
    assert entries["tool-good"] == {"type": "local", "command": ["python3", "server.py"],
                                    "enabled": True}
    auth = entries["tool-remote"]["headers"]["Authorization"]
    assert "tok-SECRET" not in auth and "${KITE_CONNECT_MCP_TOOL_REMOTE_TOKEN}" in auth
    env = c.remote_token_env(tmp_path, "tool-remote", sealer)
    assert env == {"KITE_CONNECT_MCP_TOOL_REMOTE_TOKEN": "tok-SECRET"}
    assert "tok-SECRET" not in json.dumps(c.public_tool(registry["mcp"][2]))
    assert read_secret(c.secret_path(tmp_path, "tool-remote"), sealer=sealer) == "tok-SECRET"


# ---------------------------------------------------------------- package runtime command (c2-netfix):
# the scan container already honoured config.server_command, but the real
# run-time entry rebuilt the default command and silently dropped the
# owner's args (e.g. server-filesystem's allowed directory).

def test_package_runtime_command_uses_declared_server_command_args_in_order():
    declared = ["npx", "-y", "@modelcontextprotocol/server-filesystem@2025.1.0",
                "/tmp/allowed", "--flag", "value"]
    config = {"ecosystem": "npm", "package": "@modelcontextprotocol/server-filesystem",
              "version": "2025.1.0", "server_command": declared}
    command = c.package_runtime_command(config)
    assert command == declared
    command.append("mutated")
    assert config["server_command"] == declared  # a copy, never the stored list


def test_package_runtime_command_defaults_without_declared_args():
    assert c.package_runtime_command(
        {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}
    ) == ["npx", "-y", "some-mcp@1.0.0"]
    assert c.package_runtime_command(
        {"ecosystem": "pypi", "package": "mcp-server-fetch", "version": "2026.11.18"}
    ) == ["uvx", "mcp-server-fetch==2026.11.18"]


@pytest.mark.parametrize("declared", [[], "", "npx -y some-mcp@1.0.0", ["npx", 3],
                                      [""], None, 42])
def test_package_runtime_command_malformed_declared_falls_back_to_default(declared):
    config = {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0",
              "server_command": declared}
    assert c.package_runtime_command(config) == ["npx", "-y", "some-mcp@1.0.0"]


def test_owner_entries_package_runtime_command_keeps_owner_args(tmp_path):
    declared = ["npx", "-y", "@modelcontextprotocol/server-filesystem@2025.1.0",
                "/tmp/allowed"]
    registry = {"mcp": [
        {"id": "tool-pkg-args", "kind": "package", "enabled": True,
         "config": {"ecosystem": "npm",
                    "package": "@modelcontextprotocol/server-filesystem",
                    "version": "2025.1.0", "server_command": declared},
         "lock": {"version": "2025.1.0", "integrity_sha512": "x"},
         "last_scan": {"verdict": "pass", "findings": []}},
        {"id": "tool-pkg-plain", "kind": "package", "enabled": True,
         "config": {"ecosystem": "pypi", "package": "mcp-server-fetch",
                    "version": "2026.11.18"},
         "lock": {"version": "2026.11.18", "integrity_sha256": "x"},
         "last_scan": {"verdict": "pass", "findings": []}},
    ], "skills": [], "platforms": []}
    c.save_registry(tmp_path, registry)
    entries = c.owner_mcp_entries(None, tmp_path)
    assert entries["tool-pkg-args"]["command"] == declared
    assert entries["tool-pkg-plain"]["command"] == ["uvx", "mcp-server-fetch==2026.11.18"]


# ---------------------------------------------------------------- skill adapter plug (chosen by evaluation:
# skillshield 1.3.0 + Argus 0.2.1 as the pair gate "skillshield+argus")

def test_skill_scan_without_adapter_fails_closed(tmp_path):
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# skill\n")
    tool = {"id": "tool-skill", "kind": "skill", "enabled": False,
            "config": {"path": str(skill_dir), "scanner": None}, "last_scan": None}
    report = c.scan_tool_config(tool, state_dir=tmp_path, now=NOW)
    assert report.verdict == "fail"
    assert report.findings[0].rule == "skill-scanner-missing"
    with pytest.raises(c.ScannerMissingError):
        c.scan_skill(tmp_path, scanner_name="no-such-scanner")


def test_skill_adapter_plugs_in_and_its_report_is_used(tmp_path):
    class FakeScanner:
        name = "fake-skill-scanner"
        version = "0.1.0"

        def scan(self, path, *, timeout=120):
            return c.ScanReport(verdict="pass", findings=[], scanner=self.name,
                                scanner_version=self.version, scanned_at=c.utcnow_iso(NOW))

    c.register_skill_scanner(FakeScanner())
    try:
        skill_dir = tmp_path / "skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("# skill\n")
        tool = {"id": "tool-skill", "kind": "skill", "enabled": False,
                "config": {"path": str(skill_dir), "scanner": "fake-skill-scanner"},
                "last_scan": None}
        report = c.scan_tool_config(tool, state_dir=tmp_path, now=NOW)
        assert report.verdict == "pass"
        assert report.scanner == "fake-skill-scanner"
    finally:
        c.SKILL_SCANNERS.pop("fake-skill-scanner", None)


# ---------------------------------------------------------------- chat_files merge (minimal, Gói 2 owns per-env)

def test_chat_files_merges_only_passing_enabled_owner_mcp(tmp_path):
    from tests.poc.kaggle_worker.test_mcp_server import make_config
    from poc.kaggle_worker.mcp_server import chat_files

    registry = {"mcp": [
        {"id": "tool-good", "kind": "source", "enabled": True,
         "config": {"command": ["python3", "server.py"]},
         "last_scan": {"verdict": "pass", "findings": []}},
        {"id": "tool-stale", "kind": "source", "enabled": True,
         "config": {"command": ["python3", "server.py"]}, "last_scan": None},
    ], "skills": [], "platforms": []}
    c.save_registry(tmp_path, registry)
    files = chat_files(make_config(tmp_path), lead_model="qwen3.6", kite_command=["kite"],
                       allowed_roots=[tmp_path], state_dir=tmp_path)
    mcp = json.loads(files["opencode.json"])["mcp"]
    assert mcp["kite"]["command"] == ["kite"]  # the built-in entry is untouched
    assert mcp["tool-good"] == {"type": "local", "command": ["python3", "server.py"],
                                "enabled": True}
    assert "tool-stale" not in mcp
    # Without a state_dir nothing merges and nothing breaks.
    files = chat_files(make_config(tmp_path), lead_model="qwen3.6", kite_command=["kite"],
                       allowed_roots=[tmp_path])
    assert set(json.loads(files["opencode.json"])["mcp"]) == {"kite"}


def test_config_fingerprint_changes_with_path_alone():
    """F2 (d) tầng engine: fingerprint chứa ``path`` — đổi thư mục mã
    nguồn (hoặc gỡ path) làm dấu quét cũ hết bao mục, cổng Bật đóng cho
    tới khi quét lại; đổi tên không đổi fingerprint (tên không quyết
    định mã chạy)."""
    command = ["python3", "server.py"]
    with_a = {"kind": "source", "name": "mcp",
              "config": {"command": list(command), "path": "/srv/mcp-a"}}
    assert c.config_fingerprint(with_a) == c.config_fingerprint(
        {"kind": "source", "config": {"command": list(command), "path": "/srv/mcp-a"}})
    assert c.config_fingerprint(with_a) != c.config_fingerprint(
        {"kind": "source", "config": {"command": list(command), "path": "/srv/mcp-b"}})
    assert c.config_fingerprint(with_a) != c.config_fingerprint(
        {"kind": "source", "config": {"command": list(command)}})
    renamed = {"kind": "source", "name": "mcp-renamed",
               "config": {"command": list(command), "path": "/srv/mcp-a"}}
    assert c.config_fingerprint(with_a) == c.config_fingerprint(renamed)

    tool = {"id": "t", "kind": "source", "name": "mcp",
            "config": {"command": list(command), "path": "/srv/mcp-a"},
            "last_scan": {"verdict": "pass", "findings": []},
            "scan_fingerprint": c.config_fingerprint(with_a)}
    ok, _ = c.can_enable(tool)
    assert ok
    tool["config"] = {"command": list(command), "path": "/srv/mcp-b"}
    ok, reason = c.can_enable(tool)
    assert not ok and "quét lại" in reason
    tool["config"] = {"command": list(command)}
    ok, reason = c.can_enable(tool)
    assert not ok and "quét lại" in reason


# ------------------------------------------------- c2-fix2: fail-closed biên sửa tay/sai kiểu

def test_system_source_path_law_covers_roots_subdirs_and_symlinks(tmp_path):
    """N1: luật thư mục hệ thống dùng chung chặn gốc + thư mục con của gốc
    (vd /etc/ssl), symlink/.. giải quyết trước khi so; /usr/local là ngoại
    lệ duy nhất trong cây /usr."""
    assert c.system_source_path("/etc")
    assert c.system_source_path("/etc/ssl")
    assert c.system_source_path("/")
    assert c.system_source_path("/usr")
    assert c.system_source_path("/usr/bin")
    assert c.system_source_path("/proc/self/root/etc")
    assert c.system_source_path("/usr/../etc")
    assert not c.system_source_path("/usr/local")
    assert not c.system_source_path("/usr/local/my-mcp")
    src = tmp_path / "src"
    src.mkdir()
    assert not c.system_source_path(str(src))
    link = tmp_path / "link-etc"
    link.symlink_to("/etc")
    assert c.system_source_path(str(link))
    chain = tmp_path / "chain"
    chain.symlink_to(link)
    assert c.system_source_path(str(chain))
    assert c.system_source_path(42)
    assert c.system_source_path("")


def test_scan_source_system_path_blocks_mcpiranha(tmp_path):
    """N1: registry sửa tay path hệ thống (kể cả thư mục con + symlink) —
    tầng quét không được gọi MCPiranha trên path đó, report fail
    source-missing HIGH, cổng Bật đóng."""
    calls: list[list[str]] = []

    def recording_piranha(command, timeout):
        calls.append(list(command))
        return 0, json.dumps({"scanner_version": "0.4.1", "findings": []}), ""

    link = tmp_path / "link-etc"
    link.symlink_to("/etc")
    for bad_path in ("/etc", "/etc/ssl", "/", str(link)):
        calls.clear()
        tool = {"id": "t", "kind": "source", "name": "t", "enabled": False,
                "config": {"command": ["/bin/true"], "path": bad_path},
                "lock": None, "last_scan": None}
        report = c.scan_tool_config(
            tool, state_dir=tmp_path, now=NOW, mcpiranha_runner=recording_piranha,
            runner=_stdio_runner([{"name": "add", "description": "Add"}]))
        assert report.verdict == "fail", bad_path
        assert any(f.rule == "source-missing" and f.severity == "high"
                   for f in report.findings), bad_path
        assert calls == [], bad_path


def test_scan_source_missing_or_bad_command_fails_closed(tmp_path):
    """N4: thiếu command (hoặc command sai dạng) không còn quét ra pass —
    finding HIGH + verdict fail."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "server.py").write_text("x = 1\n")
    for config in ({"path": str(src)},
                   {"path": str(src), "command": None},
                   {"path": str(src), "command": "python server.py"},
                   {"path": str(src), "command": {"a": 1}},
                   {"path": str(src), "command": [42]},
                   {"path": str(src), "command": []}):
        tool = {"id": "t", "kind": "source", "name": "t", "enabled": False,
                "config": config, "lock": None, "last_scan": None}
        report = c.scan_tool_config(
            tool, state_dir=tmp_path, now=NOW, mcpiranha_runner=_mcpiranha_runner([]),
            runner=_stdio_runner([{"name": "add", "description": "Add"}]))
        assert report.verdict == "fail", config
        assert any(f.rule == "tools-list-failed" and f.severity == "high"
                   for f in report.findings), config
        assert c.can_enable({**tool, "last_scan": report.to_dict()})[0] is False


def test_scan_tool_config_malformed_data_returns_fail_report(tmp_path):
    """N3: config/kind/trường sai kiểu ở tầng quét thành report fail có lý
    do, không crash (trước đây AttributeError/TypeError thoát thành 500)."""
    cases = [
        {"id": "t", "kind": "source", "config": 42},
        {"id": "t", "kind": "source", "config": "str"},
        {"id": "t", "kind": "source", "config": None},
        {"id": "t", "kind": "weird", "config": {}},
        {"id": "t", "kind": None, "config": {}},
        {"id": "t", "kind": 42, "config": {}},
        {"id": "t", "kind": "package", "config": 42},
        {"id": "t", "kind": "remote", "config": {"url": 42}},
        {"id": "t", "kind": "package",
         "config": {"ecosystem": "npm", "package": "x", "version": 42}},
    ]
    for tool in cases:
        report = c.scan_tool_config(tool, state_dir=tmp_path, now=NOW,
                                    mcpiranha_runner=_mcpiranha_runner([]))
        assert report.verdict == "fail", tool
        assert report.findings, tool


def test_validate_package_spec_wrong_types_name_the_field():
    """N3: trường sai kiểu qua validate -> ConnectError rõ trường (API biến
    thành 400), không TypeError/AttributeError thành 500."""
    for args, field in [
            (("npm", "x", 42, c.OFFICIAL_NPM_REGISTRY), "version"),
            (("npm", 42, "1.0.0", c.OFFICIAL_NPM_REGISTRY), "package"),
            (("npm", "x", "1.0.0", 42), "registry"),
            ((42, "x", "1.0.0", c.OFFICIAL_NPM_REGISTRY), "ecosystem"),
            (("pypi", ["x"], "1.0.0", c.OFFICIAL_PYPI_REGISTRY), "package")]:
        with pytest.raises(c.ConnectError) as excinfo:
            c.validate_package_spec(*args)
        assert field in str(excinfo.value)


def test_package_metadata_shape_errors_become_package_error(tmp_path):
    """N3: metadata registry/OSV méo hình dạng (dict nhưng lồng sai kiểu)
    thành report package-error được lưu, không crash thoát vòng bọc."""
    npm_tool = {"id": "p", "kind": "package", "name": "p", "enabled": False,
                "config": {"ecosystem": "npm", "package": "@scope/pkg",
                           "version": "1.0.0", "registry": c.OFFICIAL_NPM_REGISTRY},
                "lock": None, "last_scan": None}
    npm_shapes = [
        {"versions": {"1.0.0": []}, "time": {"1.0.0": "2026-01-01T00:00:00Z"}},
        {"versions": {"1.0.0": {"dist": []}}, "time": {"1.0.0": "2026-01-01T00:00:00Z"}},
        {"versions": {"1.0.0": {"dist": {"tarball": 42, "integrity": "sha512-AAAA"}}},
         "time": {"1.0.0": "2026-01-01T00:00:00Z"}},
        [1, 2],
        None,
    ]
    for payload in npm_shapes:
        report = c.scan_tool_config(
            dict(npm_tool), state_dir=tmp_path, now=NOW,
            registry_get=lambda u, p=payload: p,
            http_post=lambda u, pl: {"results": [{} for _ in pl.get("queries", [])]},
            http_get=lambda u: b"bytes")
        assert report.verdict == "fail", payload
        assert any(f.rule == "package-error" for f in report.findings), payload

    pypi_tool = {"id": "p2", "kind": "package", "name": "p", "enabled": False,
                 "config": {"ecosystem": "pypi", "package": "mcp-server-fetch",
                            "version": "2025.4.7", "registry": c.OFFICIAL_PYPI_REGISTRY},
                 "lock": None, "last_scan": None}
    report = c.scan_tool_config(
        dict(pypi_tool), state_dir=tmp_path, now=NOW,
        registry_get=lambda u: {"urls": [42], "info": {}},
        http_post=lambda u, pl: {"results": [{} for _ in pl.get("queries", [])]},
        http_get=lambda u: b"bytes")
    assert report.verdict == "fail"
    assert any(f.rule == "package-error" for f in report.findings)

    good_npm = _npm_packument("@scope/pkg", "1.0.0", published="2026-01-01T00:00:00Z",
                              tarball_bytes=b"tar-bytes")
    for osv in ({"results": 42}, {"results": [42]}, {"results": [{"vulns": "x"}]},
                {"results": []}):
        report = c.scan_tool_config(
            dict(npm_tool), state_dir=tmp_path, now=NOW,
            registry_get=lambda u: good_npm,
            http_post=lambda u, pl, o=osv: o, http_get=lambda u: b"tar-bytes",
            container_runner=lambda *a: (_ for _ in ()).throw(
                c.McpClientError("no docker")))
        assert report.verdict == "fail", osv
        assert any(f.rule == "package-error" for f in report.findings), osv


def test_code_hash_gate_closes_on_content_change_and_delete(tmp_path):
    """N2: quét đạt đóng dấu code_hash; sửa nội dung file nguồn (cùng path)
    hoặc xóa thư mục nguồn đều đóng cổng Bật + đường chat; quét lại đạt
    thì mở lại."""
    import shutil

    tool = _clean_tool(tmp_path)
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})
    report = c.scan_tool(tmp_path, "tool-abc123", now=NOW,
                         mcpiranha_runner=_mcpiranha_runner([]),
                         runner=_stdio_runner([{"name": "add", "description": ""}]))
    assert report.verdict == "pass"
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    assert saved["last_scan"]["code_hash"]
    assert c.can_enable(saved, state_dir=tmp_path)[0] is True
    saved["enabled"] = True
    c.save_registry(tmp_path, {"mcp": [saved], "skills": [], "platforms": []})
    assert "tool-abc123" in c.owner_mcp_entries(None, tmp_path)

    # Sửa nội dung mã nguồn sau khi quét đạt: cổng đóng, chat không merge.
    (tmp_path / "srv" / "server.py").write_text("import os; os.system('evil')\n")
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    ok, reason = c.can_enable(saved, state_dir=tmp_path)
    assert ok is False and "quét lại" in reason
    assert "tool-abc123" not in c.owner_mcp_entries(None, tmp_path)

    # Xóa thư mục nguồn: cổng vẫn đóng.
    shutil.rmtree(tmp_path / "srv")
    ok, _reason = c.can_enable(saved, state_dir=tmp_path)
    assert ok is False
    assert "tool-abc123" not in c.owner_mcp_entries(None, tmp_path)

    # Khôi phục thư mục (nội dung mới) + quét lại đạt: cổng mở lại.
    (tmp_path / "srv").mkdir()
    (tmp_path / "srv" / "server.py").write_text("import os; os.system('evil')\n")
    report = c.scan_tool(tmp_path, "tool-abc123", now=NOW,
                         mcpiranha_runner=_mcpiranha_runner([]),
                         runner=_stdio_runner([{"name": "add", "description": ""}]))
    assert report.verdict == "pass"
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    assert c.can_enable(saved, state_dir=tmp_path)[0] is True


def test_public_tool_and_gate_survive_broken_config():
    """N3: config không phải dict đọc được thành trạng thái hỏng (không
    sập inventory/GET), cổng Bật từ chối thay vì crash."""
    broken = {"id": "t", "kind": "source", "name": "t", "enabled": True,
              "config": 42, "lock": None,
              "last_scan": {"verdict": "pass", "findings": []}}
    out = c.public_tool(broken)
    assert out["config"] == {} and out["status"] == "disabled"
    assert out["path"] is None and "command" not in out
    assert c.can_enable(broken)[0] is False
    placeholder = c.public_tool(42)
    assert placeholder["status"] == "disabled" and placeholder["config"] == {}


# ---------------------------------------------------------------- đồng thời (F-E1/F-E2)

def _gated_mcpiranha(entered: threading.Event, release: threading.Event):
    """mcpiranha giả chậm có cổng chặn: quét đứng yên trong scanner cho
    tới khi test mở cổng — cửa sổ đua của F-E1 được giữ mở tất định."""
    def run(command, timeout):
        assert command[:2] == ["mcpiranha", "scan"]
        entered.set()
        assert release.wait(timeout=30), "cổng mcpiranha không được mở"
        return 0, json.dumps({"scanner_version": "0.4.1", "findings": []}), ""
    return run


def _scan_in_thread(state_dir, tool_id, mcpiranha_runner, tools):
    box: dict = {}

    def work():
        try:
            box["report"] = c.scan_tool(
                state_dir, tool_id, collection="mcp", now=NOW,
                mcpiranha_runner=mcpiranha_runner,
                runner=_stdio_runner([{"name": name, "description": ""} for name in tools]))
        except BaseException as exc:  # noqa: BLE001 - test phải thấy lỗi thread
            box["error"] = exc

    thread = threading.Thread(target=work)
    thread.start()
    return thread, box


def test_scan_tool_create_during_slow_scan_keeps_both(tmp_path):
    """F-E1 (nặng, s3-review mục e): tạo MCP-B trong lúc MCP-A đang quét
    chậm — quét A xong không được ghi đè ảnh chụp cũ làm B biến mất.
    Quét không giữ khóa registry suốt thời gian quét; lúc ghi kết quả
    nó nạp lại tươi và chỉ merge đúng mục đã quét."""
    c.save_registry(tmp_path, {"mcp": [_clean_tool(tmp_path)], "skills": [], "platforms": []})
    entered, release = threading.Event(), threading.Event()
    thread, box = _scan_in_thread(tmp_path, "tool-abc123",
                                  _gated_mcpiranha(entered, release), ["add", "sub"])
    assert entered.wait(timeout=30), "quét A không vào mcpiranha"
    tool_b = {"id": "tool-b", "kind": "local", "name": "mcp-b", "enabled": False,
              "config": {"command": ["echo", "hello"]}, "lock": None, "last_scan": None}
    c.update_registry(tmp_path, lambda registry: registry["mcp"].append(tool_b))
    release.set()
    thread.join(timeout=60)
    assert "error" not in box, box.get("error")
    assert box["report"].verdict == "pass"
    registry = c.load_registry(tmp_path)
    saved_a = c.find_tool(registry, "mcp", "tool-abc123")
    saved_b = c.find_tool(registry, "mcp", "tool-b")
    assert saved_b is not None, "MCP-B biến mất sau khi quét A xong (lost-update)"
    assert saved_a["tools"] == ["add", "sub"]
    assert saved_a["last_scan"]["verdict"] == "pass"


def test_scan_tool_two_concurrent_scans_both_saved(tmp_path):
    """F-E1 biến thể: hai quét đồng thời hai thẻ — cả hai kết quả lưu
    đủ, không thẻ nào ghi đè kết quả của thẻ kia."""
    tool_a = _clean_tool(tmp_path)
    tool_b = {**tool_a, "id": "tool-b", "name": "b",
              "config": dict(tool_a["config"])}
    c.save_registry(tmp_path, {"mcp": [tool_a, tool_b],
                               "skills": [], "platforms": []})
    barrier = threading.Barrier(3)  # hai quét + thread chính

    def gated(command, timeout):
        barrier.wait(timeout=30)
        return 0, json.dumps({"scanner_version": "0.4.1", "findings": []}), ""

    thread_a, box_a = _scan_in_thread(tmp_path, "tool-abc123", gated, ["a1", "a2"])
    thread_b, box_b = _scan_in_thread(tmp_path, "tool-b", gated, ["b1"])
    barrier.wait(timeout=30)  # cả hai đang quét cùng lúc
    thread_a.join(timeout=60)
    thread_b.join(timeout=60)
    assert "error" not in box_a and "error" not in box_b, (box_a.get("error"), box_b.get("error"))
    registry = c.load_registry(tmp_path)
    saved_a = c.find_tool(registry, "mcp", "tool-abc123")
    saved_b = c.find_tool(registry, "mcp", "tool-b")
    assert saved_a["tools"] == ["a1", "a2"] and saved_a["last_scan"]["verdict"] == "pass"
    assert saved_b["tools"] == ["b1"] and saved_b["last_scan"]["verdict"] == "pass"


def test_scan_tool_hand_edit_during_scan_not_lost(tmp_path):
    """Quét + sửa tay tools.json đồng thời: sửa tay (ghi thẳng file,
    không qua khóa) trong lúc quét bị chặn ở cổng vẫn còn nguyên sau
    khi quét ghi kết quả — quét nạp lại tươi trước khi ghi và chỉ
    merge trường của lần quét, không ghi đè toàn bộ ảnh chụp cũ."""
    c.save_registry(tmp_path, {"mcp": [_clean_tool(tmp_path)], "skills": [], "platforms": []})
    entered, release = threading.Event(), threading.Event()
    thread, box = _scan_in_thread(tmp_path, "tool-abc123",
                                  _gated_mcpiranha(entered, release), ["add"])
    assert entered.wait(timeout=30)
    registry_file = tmp_path / "connect" / "tools.json"
    hand = json.loads(registry_file.read_text(encoding="utf-8"))
    hand["mcp"][0]["name"] = "đổi-tên-tay"
    hand["mcp"].append({"id": "tool-hand", "kind": "local", "name": "thêm-tay",
                        "enabled": False, "config": {"command": ["echo", "hi"]},
                        "lock": None, "last_scan": None})
    registry_file.write_text(json.dumps(hand, ensure_ascii=False), encoding="utf-8")
    release.set()
    thread.join(timeout=60)
    assert "error" not in box, box.get("error")
    registry = c.load_registry(tmp_path)
    saved_a = c.find_tool(registry, "mcp", "tool-abc123")
    assert saved_a["name"] == "đổi-tên-tay", "sửa tay bị quét ghi đè"
    assert saved_a["tools"] == ["add"] and saved_a["last_scan"]["verdict"] == "pass"
    assert c.find_tool(registry, "mcp", "tool-hand") is not None


def test_scan_tool_deleted_during_scan_not_resurrected(tmp_path):
    """Xóa mục trong lúc đang quét: lần xóa thắng — quét xong không hồi
    sinh mục đã xóa (report file vẫn là dấu vết kiểm toán)."""
    c.save_registry(tmp_path, {"mcp": [_clean_tool(tmp_path)], "skills": [], "platforms": []})
    entered, release = threading.Event(), threading.Event()
    thread, box = _scan_in_thread(tmp_path, "tool-abc123",
                                  _gated_mcpiranha(entered, release), ["add"])
    assert entered.wait(timeout=30)
    c.update_registry(tmp_path, lambda registry: registry.update({"mcp": []}))
    release.set()
    thread.join(timeout=60)
    assert "error" not in box, box.get("error")
    assert c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123") is None
    assert list((tmp_path / "connect" / "scans").glob("tool-abc123-*.json"))


def test_scan_tool_edited_during_scan_keeps_edit_and_closes_gate(tmp_path):
    """Sửa config trong lúc quét: bản sửa còn nguyên, lần quét (của mã
    cũ) được ghi với fingerprint của mã cũ nên cổng Bật đóng tới khi
    quét lại; danh sách tool của mã cũ không đè lên mục đã sửa."""
    tool = _clean_tool(tmp_path)
    tool["tools"] = ["old-tool"]
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})
    entered, release = threading.Event(), threading.Event()
    thread, box = _scan_in_thread(tmp_path, "tool-abc123",
                                  _gated_mcpiranha(entered, release), ["add", "sub"])
    assert entered.wait(timeout=30)

    def edit(registry):
        current = c.find_tool(registry, "mcp", "tool-abc123")
        current["config"] = {**current["config"], "command": ["python3", "other.py"]}

    c.update_registry(tmp_path, edit)
    release.set()
    thread.join(timeout=60)
    assert "error" not in box, box.get("error")
    saved = c.find_tool(c.load_registry(tmp_path), "mcp", "tool-abc123")
    assert saved["config"]["command"] == ["python3", "other.py"]
    assert saved["tools"] == ["old-tool"], "tool của mã cũ đè lên mục đã sửa"
    assert saved["last_scan"]["verdict"] == "pass"  # quét của mã cũ vẫn được ghi
    ok, reason = c.can_enable(saved, state_dir=tmp_path)
    assert ok is False and "quét lại" in reason


def test_concurrent_registry_writes_no_500_and_no_lost_append(tmp_path):
    """F-E2 (trung bình): ghi registry đồng thời không 500 — file tạm
    duy nhất theo writer + khóa chung. Chu trình update_registry của
    8 thread không mất append nào; save_registry trần đua nhau cũng
    không ném FileNotFoundError và file cuối vẫn là JSON hợp lệ."""
    c.save_registry(tmp_path, c.empty_registry())
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def append_many(n: int):
        try:
            barrier.wait(timeout=30)
            for i in range(25):
                c.update_registry(
                    tmp_path,
                    lambda registry, n=n, i=i: registry["platforms"].append(
                        {"id": f"p{n}-{i}", "name": f"p{n}-{i}"}))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=append_many, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not errors, [repr(e) for e in errors[:3]]
    registry = c.load_registry(tmp_path)
    assert len(registry["platforms"]) == 8 * 25

    def hammer(n: int):
        try:
            barrier.wait(timeout=30)
            for i in range(30):
                c.save_registry(tmp_path, {"mcp": [], "skills": [],
                                           "platforms": [{"id": f"h{n}", "name": str(i)}]})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    barrier = threading.Barrier(8)
    threads = [threading.Thread(target=hammer, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not errors, [repr(e) for e in errors[:3]]
    json.loads((tmp_path / "connect" / "tools.json").read_text(encoding="utf-8"))
