"""Restart Kite's own services the way this machine actually runs them.

The web's ``POST /api/system/restart`` ends here. Three topologies exist:

- **Compose** (``KITE_DEPLOY=compose``): the host's ``kite-stack`` restarts the
  containers; the web only queues a request file (``stack.request``).
- **systemd**: the unit (``deploy/kite-gateway.service`` /
  ``deploy/kite-workflow-worker.service``) is installed, so ``systemctl
  restart`` is the right lever.
- **Plain processes** (the full-deploy script, a dev shell): no unit exists,
  so the service is restarted by hand — find the running process, prove from
  its command line that it really is this Kite service with this config,
  stop it, spawn it again detached, and only report success once it answers.

The plain-process path never kills a process it cannot identify: a foreign
program holding the gateway port is reported, not touched, and several
same-config processes are refused rather than guessed at. The respawn runs
with the web's environment, plus the browser variables
(``KITE_BROWSER_EXECUTABLE``, ``KITE_PAGES_BROWSER``) inherited from the
old process's ``/proc/<pid>/environ`` when the web itself lacks them, so a
restart cannot silently strip the Chromium path the service had; the old
process's proxy variables, when it carried any, replace the web's instead,
so a restart cannot swap the gateway's deliberate egress proxy for the
web's raw one. User-facing
errors are short Vietnamese sentences; the technical detail (raw stderr,
PIDs, log path) rides along in ``detail`` for the audit log.
"""

from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time

TERM_TIMEOUT = 15.0        # SIGTERM grace before SIGKILL
KILL_TIMEOUT = 5.0         # wait for the process to disappear after SIGKILL
GATEWAY_TIMEOUT = 300.0    # wait for the respawned gateway to answer /status;
                           # slow starts on a loaded machine took ~44-120s (Pha 4
                           # System), so 30s reported a false "did not come back"
                           # failure while the gateway was in fact recovering
WORKER_GRACE = 5.0         # a workflow worker that survives this long is up
POLL = 0.2


@dataclass(frozen=True)
class ServiceSpec:
    unit: str                    # systemd unit / name the web asks for
    label: str                   # how the person knows it ("gateway")
    tail: tuple[str, ...]        # CLI words after --config ("gateway", "serve")
    log_name: str                # <state_dir>/logs/<log_name>
    uses_gateway_port: bool      # identified by its listening socket, not a scan


SPECS = {
    "kite-gateway": ServiceSpec("kite-gateway", "gateway", ("gateway", "serve"),
                                "gateway.log", True),
    "kite-workflow-worker": ServiceSpec("kite-workflow-worker", "workflow worker",
                                        ("workflow", "worker"), "workflow-worker.log", False),
}


# ---------------------------------------------------------------------------- seams
# Small module-level functions so tests can replace identification, killing,
# spawning and health checks without touching real processes.

def _in_compose() -> bool:
    from . import stack

    return stack.in_compose()


def _stack_request(services: list[str]) -> dict:
    from . import stack

    return stack.request("restart", services=services)


def _systemd_unit_exists(unit: str) -> bool:
    """True when systemd knows the unit (``systemctl cat`` finds its file).

    On a machine without systemd (or without the unit) ``systemctl`` exits
    non-zero, which is exactly the signal to take the plain-process path.
    """
    try:
        done = subprocess.run(["systemctl", "cat", unit], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _run_systemctl_restart(units: list[str]) -> tuple[int, str]:
    done = subprocess.run(["sudo", "-n", "systemctl", "restart", *units],
                          capture_output=True, text=True, timeout=120)
    return done.returncode, done.stderr.strip()


def _listen_pid(port: int, proc_root: Path) -> int | None:
    """PID listening on ``port`` (TCP), from /proc/net/tcp{,6} + fd links."""
    inodes: set[str] = set()
    for name in ("tcp", "tcp6"):
        try:
            lines = (proc_root / "net" / name).read_text(encoding="ascii", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A":        # 0A = LISTEN
                continue
            try:
                local_port = int(fields[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if local_port == port:
                inodes.add(fields[9])
    if not inodes:
        return None
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fds = list((entry / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("socket:[") and target[8:-1] in inodes:
                return int(entry.name)
    return None


def _read_cmdline(pid: int, proc_root: Path) -> list[str]:
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


# Browser env the respawned service inherits from its predecessor when the
# web process itself lacks it. 04/12: the web was started without
# KITE_BROWSER_EXECUTABLE, so the gateway it respawned lost the Chromium
# path the old gateway had and the browser page died. Allowlisted names
# only — the old process's whole environment (secrets included) must never
# ride into the respawn.
_PRESERVED_ENV_NAMES = ("KITE_BROWSER_EXECUTABLE", "KITE_PAGES_BROWSER")

# Proxy env the respawned service inherits from its predecessor — here the
# old process wins, unlike the browser names above. 04/12 (Pha 3 V2-A): the
# deploy script starts the gateway with a local-forwarder proxy
# (GW_PROXY_ENV) while the web process carries the machine's raw egress
# proxy, which the gateway's Chromium cannot tunnel through
# (ERR_TUNNEL_CONNECTION_FAILED to kaggle.com). The old gateway's proxy
# variables are the deliberate egress config for the gateway, so the
# respawn reproduces them exactly: a name the old gateway carried
# overrides the web's value, and a name it lacked is dropped rather than
# leaked in from the web — a leftover lowercase variant would still route
# some clients through the raw proxy. A blank old value counts as unset,
# so a gateway deliberately started without a proxy stays without one.
# When no old process carries any proxy name — the ordinary no-proxy
# machine — the web env passes through unchanged. Allowlisted names only,
# and only the names are ever reported: proxy values can carry credentials
# and must never reach a log or a detail.
_PROXY_ENV_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
                    "http_proxy", "https_proxy", "no_proxy")
# The names whose presence in an old environ means the old service had a
# proxy config at all (NO_PROXY alone configures no proxy).
_PROXY_TRIGGER_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


def _read_proc_environ(pid: int, proc_root: Path) -> dict[str, str]:
    """``/proc/<pid>/environ`` as a dict ({} when unreadable: no /proc, process gone)."""
    try:
        raw = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for part in raw.split(b"\0"):
        name, sep, value = part.partition(b"=")
        if sep and name:
            env[name.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _spawn_env(old_pids: list[int], proc_root: Path) -> tuple[dict, list[str]]:
    """The environment for the respawned service, and the names preserved.

    This process's env is the base. An allowlisted browser variable this
    process lacks (or holds blank) is filled from the old service's
    environ, first old process carrying it. The proxy variables run the
    other way: when an old process carries any of them, the old service's
    proxy config replaces this process's wholesale (see _PROXY_ENV_NAMES).
    Without a readable /proc environ the web env passes through unchanged.
    Only names are reported as preserved — never values.
    """
    env = dict(os.environ)
    preserved: list[str] = []
    old_envs = [_read_proc_environ(pid, proc_root) for pid in old_pids]
    for name in _PRESERVED_ENV_NAMES:
        if env.get(name, "").strip():
            continue
        for old in old_envs:
            value = old.get(name, "")
            if value.strip():
                env[name] = value
                preserved.append(name)
                break
    if any(name in old for old in old_envs for name in _PROXY_TRIGGER_NAMES):
        for name in _PROXY_ENV_NAMES:
            value = ""
            for old in old_envs:
                candidate = old.get(name, "")
                if candidate.strip():
                    value = candidate
                    break
            if value:
                env[name] = value
                preserved.append(name)
            else:
                env.pop(name, None)
    return env, preserved


def _proc_cwd(pid: int, proc_root: Path) -> Path | None:
    try:
        return Path(os.readlink(proc_root / str(pid) / "cwd"))
    except OSError:
        return None


def _pid_alive(pid: int, proc_root: Path) -> bool:
    try:
        stat = (proc_root / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    # state is the field after the (comm) parenthesis; Z = zombie = already gone
    state = stat.rsplit(")", 1)[-1].split()
    return bool(state) and state[0] != "Z"


def _matches(argv: list[str], cwd: Path | None, spec: ServiceSpec, config_path: Path) -> bool:
    """Prove ``argv`` is this Kite service running with ``config_path``.

    Shape: a Kite launcher (``kite``, ``kite-v2``…, possibly behind a Python
    interpreter), then ``--config <this config>``, then the service's CLI
    words. A relative config path is resolved against the process's cwd.
    Anything else — a foreign program, another config, another Kite
    subcommand — does not match and must never be killed.
    """
    if "--config" not in argv:
        return False
    i = argv.index("--config")
    program = argv[:i]
    if not any("kite" in Path(token).name for token in program):
        return False
    if i + 1 >= len(argv):
        return False
    given = Path(argv[i + 1])
    if not given.is_absolute():
        if cwd is None:
            return False
        given = cwd / given
    try:
        if given.resolve() != config_path.resolve():
            return False
    except OSError:
        return False
    return tuple(argv[i + 2:i + 2 + len(spec.tail)]) == spec.tail


def _find_service_pids(spec: ServiceSpec, config_path: Path, proc_root: Path) -> list[int]:
    """Every process whose command line proves it is ``spec`` with this config."""
    found = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        argv = _read_cmdline(pid, proc_root)
        if argv and _matches(argv, _proc_cwd(pid, proc_root), spec, config_path):
            found.append(pid)
    return sorted(found)


def _terminate(pid: int, *, term_timeout: float = TERM_TIMEOUT, kill_timeout: float = KILL_TIMEOUT,
               poll: float = POLL, proc_root: Path = Path("/proc")) -> dict:
    """SIGTERM, wait, SIGKILL only after the timeout. Reports what happened."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {"exited": True, "forced": False, "error": None}
    except PermissionError as exc:
        return {"exited": False, "forced": False, "error": f"PermissionError: {exc}"}
    deadline = time.monotonic() + term_timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid, proc_root):
            return {"exited": True, "forced": False, "error": None}
        time.sleep(poll)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return {"exited": True, "forced": True, "error": None}
    except PermissionError as exc:
        return {"exited": False, "forced": True, "error": f"PermissionError: {exc}"}
    deadline = time.monotonic() + kill_timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid, proc_root):
            return {"exited": True, "forced": True, "error": None}
        time.sleep(poll)
    return {"exited": False, "forced": True, "error": f"PID {pid} still alive after SIGKILL"}


def _spawn(argv: list[str], log_path: Path, env: dict) -> subprocess.Popen:
    """Start the service detached (own session), output appended to its log."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with log_path.open("ab") as log:
        log.write(f"\n--- kite restart {stamp}: {' '.join(argv)} ---\n".encode())
        log.flush()
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True, env=env)
    # The service outlives this request in its own session; reap it whenever
    # it eventually exits so a dead gateway never lingers as a zombie child
    # of the web process.
    threading.Thread(target=proc.wait, daemon=True, name=f"kite-reap-{proc.pid}").start()
    return proc


def _wait_gateway(host: str, port: int, proc, timeout: float) -> bool:
    """True once the respawned gateway answers GET /status with 200."""
    probe = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            conn = http.client.HTTPConnection(probe, port, timeout=2)
            conn.request("GET", "/status")
            response = conn.getresponse()
            body = response.read()
            conn.close()
            if response.status == 200 and isinstance(json.loads(body), dict):
                return True
        except (OSError, ValueError):
            pass
        time.sleep(POLL)
    return False


def _wait_worker_alive(proc, grace: float) -> bool:
    """A workflow worker has no health port: surviving the grace window is up."""
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        time.sleep(POLL)
    return proc.poll() is None


# ---------------------------------------------------------------------------- the restart

def restart_services(services: list[str], *, config_path: Path, gateway_host: str,
                     gateway_port: int, state_dir: Path,
                     kite_command: list[str] | None = None,
                     proc_root: Path = Path("/proc"),
                     term_timeout: float = TERM_TIMEOUT, kill_timeout: float = KILL_TIMEOUT,
                     gateway_timeout: float = GATEWAY_TIMEOUT,
                     worker_grace: float = WORKER_GRACE) -> dict:
    """Restart ``services`` (unit names) and report ``{ok, services, error, detail}``."""
    services = list(dict.fromkeys(services))   # trùng: mỗi dịch vụ đúng một lần (A4)
    unknown = [s for s in services if s not in SPECS]
    if unknown:
        return {"ok": False, "services": services,
                "error": f"Kite không khởi động lại được dịch vụ: {', '.join(unknown)}.",
                "detail": {"mode": "refused", "unknown": unknown}}
    if _in_compose():          # kite-stack on the host restarts the containers
        queued = _stack_request(services)
        return {"ok": True, "services": services, "queued": True,
                "request": queued["request"], "error": None,
                "detail": {"mode": "compose", "request": queued["request"]}}

    if kite_command is None:
        from .kite_executable import kite_executable

        kite_command = kite_executable()

    detail: dict = {"services": {}}
    errors: list[str] = []
    systemd_units = [s for s in services if _systemd_unit_exists(s)]
    if systemd_units:
        detail["mode"] = "systemd"
        code, stderr = _run_systemctl_restart(systemd_units)
        for unit in systemd_units:
            detail["services"][unit] = {"mode": "systemd", "returncode": code,
                                        "stderr": stderr[-300:] or None}
            if code != 0:
                errors.append(f"Không khởi động lại được {SPECS[unit].label} bằng systemd. "
                              "Chi tiết kỹ thuật đã ghi vào nhật ký kiểm toán.")
    for unit in services:
        if unit in systemd_units:
            continue
        spec = SPECS[unit]
        ok, error, svc_detail = _restart_plain_process(
            spec, config_path=config_path, gateway_host=gateway_host, gateway_port=gateway_port,
            state_dir=state_dir, kite_command=kite_command, proc_root=proc_root,
            term_timeout=term_timeout, kill_timeout=kill_timeout,
            gateway_timeout=gateway_timeout, worker_grace=worker_grace)
        detail["services"][unit] = svc_detail
        detail.setdefault("mode", "process")
        if not ok:
            errors.append(error)
    return {"ok": not errors, "services": services,
            "error": " ".join(errors) if errors else None, "detail": detail}


def _restart_plain_process(spec: ServiceSpec, *, config_path: Path, gateway_host: str,
                           gateway_port: int, state_dir: Path, kite_command: list[str],
                           proc_root: Path, term_timeout: float, kill_timeout: float,
                           gateway_timeout: float, worker_grace: float) -> tuple[bool, str | None, dict]:
    log_path = state_dir / "logs" / spec.log_name
    detail: dict = {"mode": "process", "log": str(log_path)}

    if spec.uses_gateway_port:
        listener = _listen_pid(gateway_port, proc_root)
        if listener is not None and not _matches(_read_cmdline(listener, proc_root),
                                                 _proc_cwd(listener, proc_root), spec, config_path):
            detail.update(foreign_pid=listener,
                          foreign_argv=_read_cmdline(listener, proc_root)[:4])
            return False, (f"Cổng {gateway_port} của gateway đang bị một chương trình khác giữ "
                           f"(PID {listener}), không phải gateway của Kite nên Kite không tắt nó. "
                           "Hãy kiểm tra chương trình đó rồi thử lại."), detail

    pids = _find_service_pids(spec, config_path, proc_root)
    if spec.uses_gateway_port and listener is not None and listener not in pids:
        pids.append(listener)       # verified above; the scan may race a dying fd table
    if len(pids) > 1 and not spec.uses_gateway_port:
        detail["pids"] = pids
        return False, (f"Tìm thấy nhiều tiến trình {spec.label} cùng cấu hình "
                       f"(PID {', '.join(str(p) for p in pids)}) nên Kite không tự tắt tiến trình "
                       "nào. Hãy kiểm tra thủ công rồi thử lại."), detail
    detail["was_not_running"] = not pids
    detail["old_pid"] = pids[0] if pids else None
    # Read the old service's browser and proxy env before stopping it: its
    # /proc/<pid>/environ is gone afterwards (see _spawn_env).
    spawn_env, preserved_env = _spawn_env(pids, proc_root)
    detail["preserved_env"] = preserved_env

    for pid in pids:
        outcome = _terminate(pid, term_timeout=term_timeout, kill_timeout=kill_timeout,
                             proc_root=proc_root)
        detail.setdefault("terminated", []).append({"pid": pid, **outcome})
        if not outcome["exited"]:
            if outcome["error"] and outcome["error"].startswith("PermissionError"):
                return False, (f"Không có quyền tắt tiến trình {spec.label} hiện tại (PID {pid}). "
                               "Tiến trình đó có thể thuộc người dùng khác."), detail
            return False, (f"Không tắt được tiến trình {spec.label} cũ (PID {pid}) — nó vẫn còn "
                           "chạy nên Kite không khởi động bản mới."), detail
        if outcome["forced"]:
            detail["forced_kill"] = True

    argv = [*kite_command, "--config", str(config_path), *spec.tail]
    detail["argv"] = argv
    try:
        proc = _spawn(argv, log_path, spawn_env)
    except OSError as exc:
        detail["spawn_error"] = f"{type(exc).__name__}: {exc}"
        return False, (f"Không khởi động được {spec.label} mới. Xem nhật ký tại {log_path} "
                       "để biết lý do."), detail
    detail["new_pid"] = proc.pid

    if spec.uses_gateway_port:
        if not _wait_gateway(gateway_host, gateway_port, proc, gateway_timeout):
            detail["exit_code"] = proc.poll()
            return False, (f"Gateway đã tắt nhưng không lên lại được trong {gateway_timeout:g} giây. "
                           f"Xem nhật ký tại {log_path} để biết lý do."), detail
    elif not _wait_worker_alive(proc, worker_grace):
        detail["exit_code"] = proc.poll()
        return False, (f"Workflow worker khởi động rồi thoát ngay (mã {proc.poll()}). "
                       f"Xem nhật ký tại {log_path} để biết lý do."), detail
    return True, None, detail
