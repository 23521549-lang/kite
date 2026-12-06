"""Topology-aware service restart (POST /api/system/restart's engine).

The full deploy runs the gateway as a plain process (no systemd unit, no
Compose), so a restart that only knows ``systemctl`` is a dead end there:
the toggle flips, pending shows, and the restart button can never apply it.
These tests pin the three paths — Compose queue, systemd unit, plain
process — plus the safety rule of the process path: only a process whose
command line proves it is this Kite service with this config may be
stopped; a foreign program holding the gateway port is reported, never
killed. No real service process is touched: identification runs against a
fake /proc tree, and terminate/spawn/health are seams the tests replace.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from poc.kaggle_worker import service_restart as sr

CFG = "/srv/kite/config.yaml"
GW_ARGV = ["/opt/venv/bin/python", "/srv/kite/kite-v2", "--config", CFG, "gateway", "serve"]
WF_ARGV = ["/opt/venv/bin/kite", "--config", CFG, "workflow", "worker"]
FOREIGN_ARGV = ["/usr/bin/python3", "-m", "http.server", "8787"]


def make_proc(root: Path, procs: dict[int, list[str]], listeners: dict[int, int] | None = None,
              cwds: dict[int, str] | None = None,
              environs: dict[int, dict[str, str]] | None = None) -> Path:
    """A fake /proc: cmdlines, cwd links, environs, and /proc/net/tcp LISTEN rows."""
    proc = root / "proc"
    (proc / "net").mkdir(parents=True)
    rows = ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"]
    inode = 1000
    for pid, argv in procs.items():
        (proc / str(pid) / "fd").mkdir(parents=True)
        (proc / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (proc / str(pid) / "stat").write_text(f"{pid} (kite) S 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n")
        cwd = (cwds or {}).get(pid, "/srv/kite")
        (proc / str(pid) / "cwd").symlink_to(cwd)
        if environs and pid in environs:
            (proc / str(pid) / "environ").write_bytes(
                b"\0".join(f"{k}={v}".encode() for k, v in environs[pid].items()) + b"\0")
    for port, pid in (listeners or {}).items():
        inode += 1
        rows.append(f"   0: 0100007F:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 "
                    f"00000000   100        0 {inode} 1 0000000000000000 100 0 0 10 0")
        (proc / str(pid) / "fd" / "10").symlink_to(f"socket:[{inode}]")
    (proc / "net" / "tcp").write_text("\n".join(rows) + "\n")
    (proc / "net" / "tcp6").write_text(rows[0] + "\n")
    return proc


class FakeProc:
    def __init__(self, pid: int, rc: int | None = None):
        self.pid = pid
        self._rc = rc

    def poll(self):
        return self._rc


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    """restart_services wired to seams; returns (call, record)."""
    state = tmp_path / "state"
    state.mkdir()
    config = state / "config.yaml"
    config.write_text("gateway:\n  port: 8787\n")
    record: dict = {"terminated": [], "spawned": [], "systemctl": [], "stack": []}
    monkeypatch.setattr(sr, "_in_compose", lambda: False)
    monkeypatch.setattr(sr, "_systemd_unit_exists", lambda unit: False)

    def fake_terminate(pid, **kw):
        record["terminated"].append(pid)
        return {"exited": True, "forced": False, "error": None}

    def fake_spawn(argv, log_path, env):
        record["spawned"].append({"argv": list(argv), "log": str(log_path), "env": dict(env)})
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("fake spawn\n")
        return FakeProc(5555)

    monkeypatch.setattr(sr, "_terminate", fake_terminate)
    monkeypatch.setattr(sr, "_spawn", fake_spawn)
    monkeypatch.setattr(sr, "_wait_gateway", lambda host, port, proc, timeout: True)
    monkeypatch.setattr(sr, "_wait_worker_alive", lambda proc, grace: True)

    def call(services, proc_root, **kw):
        return sr.restart_services(
            services, config_path=config, gateway_host="127.0.0.1", gateway_port=8787,
            state_dir=state, kite_command=["/srv/kite/kite-v2"], proc_root=proc_root, **kw)

    record["config"] = config
    record["state"] = state
    return call, record


# ---------------------------------------------------------------- identification

def test_listen_pid_reads_proc_net_tcp(tmp_path):
    proc = make_proc(tmp_path, {4242: GW_ARGV, 777: FOREIGN_ARGV}, listeners={8787: 4242})
    assert sr._listen_pid(8787, proc) == 4242
    assert sr._listen_pid(9999, proc) is None


def test_cmdline_match_accepts_python_plus_kite_launcher_and_direct_kite(tmp_path):
    proc = make_proc(tmp_path, {4242: GW_ARGV, 4243: WF_ARGV}, listeners={8787: 4242})
    gw = sr.SPECS["kite-gateway"]
    wf = sr.SPECS["kite-workflow-worker"]
    assert sr._matches(sr._read_cmdline(4242, proc), sr._proc_cwd(4242, proc), gw, Path(CFG))
    assert sr._matches(sr._read_cmdline(4243, proc), sr._proc_cwd(4243, proc), wf, Path(CFG))


def test_cmdline_match_rejects_foreign_wrong_config_and_wrong_service(tmp_path):
    gw = sr.SPECS["kite-gateway"]
    cases = [
        FOREIGN_ARGV,
        ["/opt/venv/bin/kite", "--config", "/other/config.yaml", "gateway", "serve"],
        ["/opt/venv/bin/kite", "--config", CFG, "web", "serve"],
        ["/opt/venv/bin/kite", "--config", CFG, "workflow", "worker"],
        ["/usr/bin/python3", "/srv/other/tool.py", "--config", CFG, "gateway", "serve"],
    ]
    for argv in cases:
        assert not sr._matches(argv, Path("/srv/kite"), gw, Path(CFG)), argv


def test_cmdline_match_resolves_a_relative_config_against_the_process_cwd():
    argv = ["/opt/venv/bin/kite", "--config", "config.yaml", "gateway", "serve"]
    assert sr._matches(argv, Path("/srv/kite"), sr.SPECS["kite-gateway"], Path(CFG))
    assert not sr._matches(argv, Path("/elsewhere"), sr.SPECS["kite-gateway"], Path(CFG))


# ---------------------------------------------------------------- topology choice

def test_compose_queues_a_stack_request_and_touches_nothing_else(rig, monkeypatch):
    call, record = rig
    monkeypatch.setattr(sr, "_in_compose", lambda: True)

    def fake_stack(services):
        record["stack"].append(services)
        return {"request": "req-1"}

    monkeypatch.setattr(sr, "_stack_request", fake_stack)
    out = call(["kite-gateway"], Path("/nonexistent-proc"))
    assert out["ok"] is True and out["queued"] is True and out["request"] == "req-1"
    assert record["stack"] == [["kite-gateway"]]
    assert record["terminated"] == [] and record["spawned"] == []


def test_systemd_unit_present_uses_systemctl_and_keeps_raw_detail(rig, monkeypatch):
    call, record = rig
    monkeypatch.setattr(sr, "_systemd_unit_exists", lambda unit: True)

    def fake_systemctl(units):
        record["systemctl"].append(units)
        return 1, "Failed to restart kite-gateway.service: Unit kite-gateway.service not found."

    monkeypatch.setattr(sr, "_run_systemctl_restart", fake_systemctl)
    out = call(["kite-gateway"], Path("/nonexistent-proc"))
    assert record["systemctl"] == [["kite-gateway"]]
    assert out["ok"] is False
    # The person sees a Vietnamese sentence; the raw systemctl text is audit detail only.
    assert "khởi động lại" in out["error"] and "not found" not in out["error"]
    assert "not found" in out["detail"]["services"]["kite-gateway"]["stderr"]
    assert record["terminated"] == [] and record["spawned"] == []


def test_systemd_success_reports_ok(rig, monkeypatch):
    call, record = rig
    monkeypatch.setattr(sr, "_systemd_unit_exists", lambda unit: True)
    monkeypatch.setattr(sr, "_run_systemctl_restart", lambda units: (0, ""))
    out = call(["kite-gateway", "kite-workflow-worker"], Path("/nonexistent-proc"))
    assert out["ok"] is True and out["error"] is None
    assert out["detail"]["mode"] == "systemd"


# ---------------------------------------------------------------- plain processes

def test_plain_process_gateway_is_verified_stopped_and_respawned(rig, tmp_path, monkeypatch):
    call, record = rig
    monkeypatch.setenv("KITE_BROWSER_EXECUTABLE", "/opt/chrome/chrome")
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/python", "/srv/kite/kite-v2", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242},
                     cwds={4242: str(record["state"])})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True and out["error"] is None
    assert record["terminated"] == [4242]
    spawned = record["spawned"][0]
    assert spawned["argv"] == ["/srv/kite/kite-v2", "--config", cfg, "gateway", "serve"]
    assert spawned["env"]["KITE_BROWSER_EXECUTABLE"] == "/opt/chrome/chrome"
    assert spawned["log"] == str(record["state"] / "logs" / "gateway.log")
    detail = out["detail"]["services"]["kite-gateway"]
    assert detail["mode"] == "process" and detail["old_pid"] == 4242 and detail["new_pid"] == 5555


# ---------------------------------------------------------------- browser env across restart (sự cố 04/12)

def test_restart_preserves_browser_env_from_the_old_gateway_when_the_web_lacks_it(rig, tmp_path, monkeypatch):
    """04/12: the web process was started without KITE_BROWSER_EXECUTABLE, so
    the gateway it respawned (env=dict(os.environ) of the web) lost the
    Chromium path the old gateway had. The respawn must inherit the browser
    env from the old gateway's /proc/<pid>/environ — allowlisted names only,
    never the whole environment."""
    call, record = rig
    monkeypatch.delenv("KITE_BROWSER_EXECUTABLE", raising=False)
    monkeypatch.delenv("KITE_PAGES_BROWSER", raising=False)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/python", "/srv/kite/kite-v2", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242},
                     environs={4242: {"KITE_BROWSER_EXECUTABLE": "/opt/chrome/chrome",
                                      "KITE_PAGES_BROWSER": "/opt/chrome/pages",
                                      "KITE_NOT_BROWSER": "must-not-carry",
                                      "SOME_SECRET": "must-not-carry"}})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    assert spawned_env["KITE_BROWSER_EXECUTABLE"] == "/opt/chrome/chrome"
    assert spawned_env["KITE_PAGES_BROWSER"] == "/opt/chrome/pages"
    assert "KITE_NOT_BROWSER" not in spawned_env and "SOME_SECRET" not in spawned_env
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == [
        "KITE_BROWSER_EXECUTABLE", "KITE_PAGES_BROWSER"]


def test_restart_web_env_wins_over_the_old_gateway_env(rig, tmp_path, monkeypatch):
    call, record = rig
    monkeypatch.setenv("KITE_BROWSER_EXECUTABLE", "/web/chrome")
    monkeypatch.delenv("KITE_PAGES_BROWSER", raising=False)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242},
                     environs={4242: {"KITE_BROWSER_EXECUTABLE": "/old/chrome",
                                      "KITE_PAGES_BROWSER": "/old/pages"}})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    assert spawned_env["KITE_BROWSER_EXECUTABLE"] == "/web/chrome"   # the web's current env wins
    assert spawned_env["KITE_PAGES_BROWSER"] == "/old/pages"          # only the gap is filled
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == ["KITE_PAGES_BROWSER"]


def test_restart_without_a_readable_old_environ_spawns_with_the_web_env(rig, tmp_path, monkeypatch):
    # No environ file at all (a platform without /proc, or the old process
    # already gone): the restart proceeds quietly with the web's env.
    call, record = rig
    monkeypatch.delenv("KITE_BROWSER_EXECUTABLE", raising=False)
    monkeypatch.delenv("KITE_PAGES_BROWSER", raising=False)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    assert "KITE_BROWSER_EXECUTABLE" not in spawned_env
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == []


def test_read_proc_environ_skips_malformed_entries(tmp_path):
    proc = tmp_path / "proc"
    (proc / "4242").mkdir(parents=True)
    (proc / "4242" / "environ").write_bytes(
        b"KITE_BROWSER_EXECUTABLE=/opt/chrome\0NOEQUALS\0EMPTY=\0\0KITE_PAGES_BROWSER=/opt/pages\0")
    env = sr._read_proc_environ(4242, proc)
    assert env == {"KITE_BROWSER_EXECUTABLE": "/opt/chrome", "EMPTY": "",
                   "KITE_PAGES_BROWSER": "/opt/pages"}
    assert sr._read_proc_environ(9999, proc) == {}
    assert sr._read_proc_environ(4242, tmp_path / "no-proc") == {}


# ---------------------------------------------------------------- proxy env across restart (Pha 3 V2-A, 04/12)

PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
WEB_PROXY = "http://web-user:WEB-SECRET-TOKEN@web-proxy.example:3128"
OLD_PROXY = "http://127.0.0.1:18081"


def _set_web_proxy(monkeypatch, value=WEB_PROXY, no_proxy="web-bypass.example"):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NO_PROXY", no_proxy)
    monkeypatch.setenv("no_proxy", no_proxy)


def test_restart_keeps_the_old_gateway_proxy_over_the_web_proxy(rig, tmp_path, monkeypatch):
    """04/12 (Pha 3 V2-A): start.sh starts the gateway with a local-forwarder
    proxy (GW_PROXY_ENV), while the web process carries the machine's raw
    egress proxy. A restart through the web used to respawn the gateway with
    the web's env, so its Chromium tunnelled through the raw proxy and died
    with ERR_TUNNEL_CONNECTION_FAILED. The old gateway's proxy config is the
    deliberate egress config for the gateway, so it must win over the web's —
    and its values (credentials included) must never reach the detail/log."""
    call, record = rig
    _set_web_proxy(monkeypatch)
    monkeypatch.setenv("ALL_PROXY", "http://web-all.example:1080")
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/python", "/srv/kite/kite-v2", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242},
                     environs={4242: {"HTTP_PROXY": OLD_PROXY, "HTTPS_PROXY": OLD_PROXY,
                                      "http_proxy": OLD_PROXY, "https_proxy": OLD_PROXY,
                                      "NO_PROXY": "localhost,127.0.0.1",
                                      "no_proxy": "localhost,127.0.0.1",
                                      "ALL_PROXY": "http://old-all.example:1080",
                                      "SOME_SECRET": "must-not-carry"}})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert spawned_env[name] == OLD_PROXY, name
    assert spawned_env["NO_PROXY"] == "localhost,127.0.0.1"
    assert spawned_env["no_proxy"] == "localhost,127.0.0.1"
    # Allowlist only: ALL_PROXY is not one of the six, so the web's value
    # stands and the old gateway's never rides along; secrets neither.
    assert spawned_env["ALL_PROXY"] == "http://web-all.example:1080"
    assert "SOME_SECRET" not in spawned_env
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == list(PROXY_NAMES)
    # Names only in the detail: no proxy value, no credential, anywhere.
    blob = str(out)
    assert "WEB-SECRET-TOKEN" not in blob and "web-proxy.example" not in blob
    assert "18081" not in blob and "must-not-carry" not in blob


def test_restart_without_old_proxy_keeps_the_web_proxy_env(rig, tmp_path, monkeypatch):
    # The old gateway carried no proxy variable at all: the respawn inherits
    # the web's proxy env unchanged (and the browser fill still works).
    call, record = rig
    _set_web_proxy(monkeypatch)
    monkeypatch.delenv("KITE_BROWSER_EXECUTABLE", raising=False)
    monkeypatch.delenv("KITE_PAGES_BROWSER", raising=False)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242},
                     environs={4242: {"KITE_BROWSER_EXECUTABLE": "/opt/chrome/chrome"}})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert spawned_env[name] == WEB_PROXY, name
    assert spawned_env["NO_PROXY"] == "web-bypass.example"
    assert spawned_env["KITE_BROWSER_EXECUTABLE"] == "/opt/chrome/chrome"
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == ["KITE_BROWSER_EXECUTABLE"]


def test_restart_old_proxy_config_drops_web_proxy_variants_the_old_gateway_lacked(rig, tmp_path, monkeypatch):
    # The old gateway's proxy config is a unit: a variant it did not carry
    # (here https_proxy, HTTP_PROXY, NO_PROXY…) must not leak in from the web
    # next to the preserved HTTPS_PROXY, or a client reading the lowercase
    # name would tunnel through the web's raw proxy again.
    call, record = rig
    _set_web_proxy(monkeypatch)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242},
                     environs={4242: {"HTTPS_PROXY": OLD_PROXY}})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    assert spawned_env["HTTPS_PROXY"] == OLD_PROXY
    for name in ("HTTP_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"):
        assert name not in spawned_env, name
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == ["HTTPS_PROXY"]


def test_restart_old_gateway_with_blank_proxy_spawns_without_a_proxy(rig, tmp_path, monkeypatch):
    # Present-but-blank in the old environ is a deliberate "no proxy" for the
    # gateway (blank counts as unset for every proxy reader): the respawn
    # must not pick the web's proxy back up.
    call, record = rig
    _set_web_proxy(monkeypatch)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242},
                     environs={4242: {"HTTP_PROXY": "", "HTTPS_PROXY": "",
                                      "http_proxy": "", "https_proxy": ""}})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    for name in PROXY_NAMES:
        assert name not in spawned_env, name
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == []


def test_restart_without_a_readable_old_environ_keeps_the_web_proxy(rig, tmp_path, monkeypatch):
    # Fail-safe: no environ file (process gone, no /proc) → web env as-is.
    call, record = rig
    _set_web_proxy(monkeypatch)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert spawned_env[name] == WEB_PROXY, name
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == []


def test_restart_preserves_browser_and_proxy_env_together(rig, tmp_path, monkeypatch):
    # The two preservations compose: the browser gap is filled from the old
    # gateway, and the old gateway's proxy overrides the web's.
    call, record = rig
    _set_web_proxy(monkeypatch)
    monkeypatch.delenv("KITE_BROWSER_EXECUTABLE", raising=False)
    monkeypatch.delenv("KITE_PAGES_BROWSER", raising=False)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242},
                     environs={4242: {"KITE_BROWSER_EXECUTABLE": "/opt/chrome/chrome",
                                      "KITE_PAGES_BROWSER": "/opt/chrome/pages",
                                      "HTTPS_PROXY": OLD_PROXY, "https_proxy": OLD_PROXY}})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    spawned_env = record["spawned"][0]["env"]
    assert spawned_env["KITE_BROWSER_EXECUTABLE"] == "/opt/chrome/chrome"
    assert spawned_env["HTTPS_PROXY"] == OLD_PROXY and spawned_env["https_proxy"] == OLD_PROXY
    assert "HTTP_PROXY" not in spawned_env and "NO_PROXY" not in spawned_env
    assert out["detail"]["services"]["kite-gateway"]["preserved_env"] == [
        "KITE_BROWSER_EXECUTABLE", "KITE_PAGES_BROWSER", "HTTPS_PROXY", "https_proxy"]


def test_spawn_env_with_a_dead_old_pid_returns_the_web_env(tmp_path, monkeypatch):
    _set_web_proxy(monkeypatch)
    env, preserved = sr._spawn_env([9999], tmp_path / "no-proc")
    assert env["HTTPS_PROXY"] == WEB_PROXY
    assert preserved == []


def test_a_foreign_program_holding_the_gateway_port_is_never_killed(rig, tmp_path):
    call, record = rig
    proc = make_proc(tmp_path, {777: FOREIGN_ARGV}, listeners={8787: 777})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is False
    assert record["terminated"] == [] and record["spawned"] == []
    assert "8787" in out["error"] and "chương trình khác" in out["error"]
    assert out["detail"]["services"]["kite-gateway"]["foreign_pid"] == 777


def test_gateway_not_running_is_started_and_says_so(rig, tmp_path):
    call, record = rig
    proc = make_proc(tmp_path, {777: FOREIGN_ARGV})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True
    assert record["terminated"] == []
    assert out["detail"]["services"]["kite-gateway"]["was_not_running"] is True


def test_gateway_that_does_not_come_back_is_a_failure_with_the_log_path(rig, tmp_path, monkeypatch):
    call, record = rig
    monkeypatch.setattr(sr, "_wait_gateway", lambda host, port, proc, timeout: False)
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is False
    assert "gateway.log" in out["error"] and "không lên lại" in out["error"]


def test_workflow_worker_is_found_by_cmdline_and_respawned(rig, tmp_path):
    call, record = rig
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "workflow", "worker"]
    proc = make_proc(tmp_path, {4243: argv, 777: FOREIGN_ARGV})
    out = call(["kite-workflow-worker"], proc)
    assert out["ok"] is True
    assert record["terminated"] == [4243]
    assert record["spawned"][0]["argv"] == ["/srv/kite/kite-v2", "--config", cfg, "workflow", "worker"]
    assert record["spawned"][0]["log"].endswith("logs/workflow-worker.log")


def test_two_workflow_workers_with_the_same_config_are_refused_not_killed(rig, tmp_path):
    call, record = rig
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "workflow", "worker"]
    proc = make_proc(tmp_path, {4243: argv, 4244: argv})
    out = call(["kite-workflow-worker"], proc)
    assert out["ok"] is False
    assert record["terminated"] == [] and record["spawned"] == []
    assert "nhiều tiến trình" in out["error"]


def test_a_process_that_will_not_die_blocks_the_respawn(rig, tmp_path, monkeypatch):
    call, record = rig
    monkeypatch.setattr(sr, "_terminate",
                        lambda pid, **kw: {"exited": False, "forced": True, "error": "still alive"})
    cfg = str(record["config"])
    argv = ["/opt/venv/bin/kite", "--config", cfg, "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is False and record["spawned"] == []
    assert "Không tắt được" in out["error"]


# ---------------------------------------------------------------- terminate mechanics

def test_terminate_escalates_to_sigkill_only_after_the_term_timeout(monkeypatch):
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(sr.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    # The process ignores SIGTERM and only dies once SIGKILL lands.
    monkeypatch.setattr(sr, "_pid_alive",
                        lambda pid, proc_root: sr.signal.SIGKILL not in [s for _, s in sent])
    out = sr._terminate(4242, term_timeout=0.05, kill_timeout=1.0, poll=0.01,
                        proc_root=Path("/proc"))
    assert out == {"exited": True, "forced": True, "error": None}
    assert [sig for _, sig in sent] == [sr.signal.SIGTERM, sr.signal.SIGKILL]


def test_terminate_reports_a_permission_error_without_killing(monkeypatch):
    def denied(pid, sig):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(sr.os, "kill", denied)
    out = sr._terminate(4242, proc_root=Path("/proc"))
    assert out["exited"] is False and out["forced"] is False
    assert "not permitted" in out["error"]


def test_terminate_treats_an_already_dead_process_as_exited(monkeypatch):
    def gone(pid, sig):
        raise ProcessLookupError()

    monkeypatch.setattr(sr.os, "kill", gone)
    out = sr._terminate(4242, proc_root=Path("/proc"))
    assert out == {"exited": True, "forced": False, "error": None}


def test_spawn_detaches_the_session_and_appends_to_the_log(tmp_path, monkeypatch):
    seen: dict = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            seen["argv"] = argv
            seen.update(kw)
            self.pid = 9999

        def wait(self):
            seen["reaped"] = True
            return 0

    monkeypatch.setattr(sr.subprocess, "Popen", FakePopen)
    log = tmp_path / "logs" / "gateway.log"
    proc = sr._spawn(["kite", "--config", CFG, "gateway", "serve"], log, {"A": "1"})
    assert proc.pid == 9999
    assert seen["start_new_session"] is True
    assert seen["env"] == {"A": "1"}
    assert seen["stdin"] == sr.subprocess.DEVNULL
    assert log.is_file() and "gateway serve" in log.read_text(encoding="utf-8")


def test_unknown_service_is_refused(rig, tmp_path):
    call, _record = rig
    proc = make_proc(tmp_path, {})
    out = call(["sshd"], proc)
    assert out["ok"] is False and "sshd" in out["error"]


# ---------------------------------------------------------------- slow gateway start (Pha 4 System)

def test_gateway_wait_default_allows_a_slow_start_under_load(rig, tmp_path, monkeypatch):
    """Pha 4 System (vòng 3, deploy fresh): the respawned gateway answered
    /status only ~44-120s after spawn on the loaded machine, so the old 30s
    deadline reported ok:false ("không lên lại được trong 30 giây") while
    the gateway was in fact up seconds later — a false failure the owner
    cannot distinguish from a real one. The production default wait must
    leave room for a slow start."""
    call, record = rig
    seen: dict = {}

    def recording_wait(host, port, proc, timeout):
        seen["timeout"] = timeout
        return True

    monkeypatch.setattr(sr, "_wait_gateway", recording_wait)
    argv = ["/opt/venv/bin/kite", "--config", str(record["config"]), "gateway", "serve"]
    proc = make_proc(tmp_path, {4242: argv}, listeners={8787: 4242})
    out = call(["kite-gateway"], proc)
    assert out["ok"] is True, out["error"]
    assert seen["timeout"] >= 300.0


def test_wait_gateway_keeps_polling_until_a_slow_gateway_answers():
    """_wait_gateway polls /status until it answers 200: a gateway that is
    slow to answer (still starting) is waited for, not failed early; a
    process that already exited fails fast instead of burning the deadline."""
    import http.server
    import json as _json
    import threading
    import time as _time

    class SlowStatus(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            _time.sleep(1.2)
            body = _json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowStatus)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert sr._wait_gateway("127.0.0.1", port, FakeProc(5555), timeout=5.0) is True
        t0 = _time.monotonic()
        assert sr._wait_gateway("127.0.0.1", port, FakeProc(5555, rc=3), timeout=30.0) is False
        assert _time.monotonic() - t0 < 5.0
    finally:
        server.shutdown()
        server.server_close()
