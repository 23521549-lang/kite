"""`kite doctor`: check that the Kite installation on this machine actually works.

Each check reads real state (services, sockets, gateway, Docker, files) and says what to run when
something is wrong. Nothing here changes the system, prints a secret, or starts a GPU session.
`kite sandbox doctor` is the deeper isolation test (it starts containers).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
from typing import Any, Callable

from .config import KiteConfig

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
MARK = {OK: "✓", WARN: "!", FAIL: "✗", SKIP: "-"}


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""


@dataclass
class Probes:
    """Everything that touches the machine, replaceable in tests."""
    run: Callable[[list[str], float], tuple[int, str]]
    http_json: Callable[[str, float], Any]
    tcp: Callable[[str, int, float], bool]
    disk_free: Callable[[Path], float]            # GiB
    which: Callable[[str], str | None]
    has_module: Callable[[str], bool]


def _run(command: list[str], timeout: float) -> tuple[int, str]:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _http_json(url: str, timeout: float) -> Any:
    import urllib.request

    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read())


def _tcp(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def default_probes() -> Probes:
    return Probes(run=_run, http_json=_http_json, tcp=_tcp,
                  disk_free=lambda path: shutil.disk_usage(path).free / 1024**3,
                  which=shutil.which, has_module=lambda name: importlib.util.find_spec(name) is not None)


def _host_port(endpoint: str, default_port: int) -> tuple[str, int]:
    host, _, port = endpoint.rpartition(":")
    if not host:
        return endpoint, default_port
    try:
        return host.strip("[]"), int(port)
    except ValueError:
        return endpoint, default_port


def classify_address(address: str) -> str:
    """'loopback' | 'private' | 'all' (wildcard) | 'public' for a listening address."""
    address = address.strip("[]").split("%")[0]
    if address in ("*", "0.0.0.0", "::"):
        return "all"
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "public"
    if ip.is_loopback:
        return "loopback"
    return "private" if ip.is_private or ip.is_link_local else "public"


def listeners(output: str) -> list[tuple[str, int]]:
    """Parse `ss -ltnH`: (address, port) of each listening TCP socket."""
    found = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[3]
        address, _, port = local.rpartition(":")
        if port.isdigit():
            found.append((address, int(port)))
    return found


def gpu_quota(p: Probes, command: str, token_file: str) -> tuple[str, str, str]:
    """(status, detail, fix) from ``kaggle quota -v``: GPU hours left this week (Kaggle CLI 2.x)."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="kite-kaggle-") as config_dir:
        code, output = p.run(["env", f"KAGGLE_CONFIG_DIR={config_dir}", f"KAGGLE_API_TOKEN={token_file}",
                              command, "quota", "-v"], 60)
    row = next((line.split(",") for line in output.splitlines() if line.startswith("GPU,")), None)
    if code != 0 or not row or len(row) < 4:
        return SKIP, "không đọc được quota GPU (bản Kaggle trên máy Kite chưa hỗ trợ đọc quota?)", ""
    from .launcher import gpu_hours_left

    remaining, total = row[2].strip(), row[3].strip()
    refresh = f", làm mới {row[4].strip()[:16]}" if len(row) > 4 and row[4].strip() else ""
    left = gpu_hours_left(output)
    low = left is not None and left < 3
    return (WARN if low else OK), f"còn {remaining} / {total}{refresh}", (
        "gần hết: bộ đo dài (polyglot ~7–11 giờ) để tuần sau" if low else "")


def mtp_datasets(notebook: Path) -> list[str]:
    """The MTP datasets the worker notebook's ROSTER knows (a model with a draft head uses MTP when its
    dataset is attached, ngram-mod otherwise)."""
    try:
        cells = json.loads(Path(notebook).read_text(encoding="utf-8"))["cells"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    text = "\n".join("".join(cell.get("source") or []) for cell in cells if isinstance(cell, dict))
    return sorted(set(re.findall(r'"mtp_dataset":\s*"([^"]+)"', text)))


def kernel_datasets(p: Probes, command: str, token_file: str, kernel: str) -> list[str] | None:
    """The datasets attached to the worker's notebook on Kaggle (``kaggle kernels pull -m``), or None."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="kite-kaggle-") as config_dir, \
            tempfile.TemporaryDirectory(prefix="kite-meta-") as folder:
        code, _output = p.run(["env", f"KAGGLE_CONFIG_DIR={config_dir}", f"KAGGLE_API_TOKEN={token_file}",
                               command, "kernels", "pull", kernel, "-p", folder, "-m"], 60)
        try:
            meta = json.loads((Path(folder) / "kernel-metadata.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    sources = meta.get("dataset_sources") if isinstance(meta, dict) else None
    return [str(source) for source in sources] if code == 0 and isinstance(sources, list) else None


def mtp_check(slugs: list[str], attached: list[str] | None) -> tuple[str, str, str]:
    if attached is None:
        return SKIP, "không đọc được danh sách dataset của notebook trên Kaggle", ""
    names = {source.rsplit("/", 1)[-1] for source in attached}
    on, off = [s for s in slugs if s in names], [s for s in slugs if s not in names]
    return OK, "; ".join(
        ([f"đã gắn {', '.join(on)}: model đó đoán token bằng MTP"] if on else [])
        + ([f"chưa gắn {', '.join(off)}: model đó đoán bằng ngram-mod (gắn ở Add Input nếu muốn thử MTP, "
            "rồi so tỷ lệ token được nhận ở dòng đoán trước)"] if off else [])), ""


def browser_missing() -> str:
    """What Kite's browser still needs on this machine ("" when nothing): Python packages, Chromium."""
    import importlib.util

    lacking = [name for name in ("playwright", "cryptography") if importlib.util.find_spec(name) is None]
    if lacking:
        return "gói " + ", ".join(lacking)
    from .browser import browser_executable, resolve_browser_executable

    # Doctor answers from the same resolver launch uses (env, then
    # Playwright's Chromium, puppeteer cache, PATH): a machine launch can
    # start a browser on is never reported missing, and one it cannot is
    # named by its actionable fix — a set-but-unusable env first.
    _path, source = resolve_browser_executable()
    if source != "none":
        return ""
    executable = browser_executable()
    if executable:
        return f"KITE_BROWSER_EXECUTABLE không thực thi được: {executable}"
    return "Chromium của Playwright"


def _prefetch_probes(config: KiteConfig, config_path: Path, p: Probes) -> dict[str, Any]:
    """Every independent probe run_checks needs, run concurrently (Việc 8).

    The checks below are built in their original order from these results —
    only the waiting overlaps: gateway HTTP, the Kaggle quota CLI, Temporal
    TCP, systemctl, ss, the Docker trio and the journal reads used to run one
    after another, so /api/system/doctor paid their sum (~0.5–0.8s under
    load). Probe calls keep their original arguments; a probe that fails the
    way the sequential code handled (gateway unreachable, disk unreadable)
    returns its exception for the check builder to report identically."""
    from concurrent.futures import ThreadPoolExecutor

    state_dir = Path(config_path).parent
    pulls = [pr for pr in config.providers if pr.adapter == "pull" and pr.enabled]
    relays = [pr for pr in config.providers if pr.adapter == "relay" and pr.enabled and pr.relay is not None]
    autostart = [pr for pr in pulls if pr.launch is not None]
    browser_workers = [pr.effective_worker_id for pr in pulls
                       if pr.launch is not None and pr.launch.via == "browser"]
    from . import stack

    in_compose = stack.in_compose()
    gateway_url = f"http://{config.gateway.host}:{config.gateway.port}"
    host, port = _host_port(config.temporal_endpoint, 7233)
    sandbox = config.sandbox
    docker_skip = sandbox is not None and in_compose and not Path("/var/run/docker.sock").exists()

    def gateway_status() -> tuple[Any, Exception | None]:
        if not (pulls or relays):
            return None, None
        try:
            return p.http_json(gateway_url + "/status", 5), None
        except Exception as exc:
            return None, exc

    def browser_state() -> tuple[str, str]:
        if not browser_workers:
            return "", ""
        from .browser import resolve_browser_executable

        missing = browser_missing()
        path, source = resolve_browser_executable()
        return missing, (path if source in ("env", "puppeteer", "path") else "")

    def web_page() -> dict | None:
        from .update import UNIT_DIR

        if not (UNIT_DIR / "kite-web.service").exists():
            return None
        from . import webui

        return webui.status()

    def spend_records() -> list[dict]:
        if not relays:
            return []
        from .journal import Journal

        return Journal(state_dir / "journal").read("spend")

    def kaggle_state() -> dict[str, Any]:
        if not autostart:
            return {}
        from .launcher import NOTEBOOK, kaggle_command

        command = kaggle_command()
        found = Path(command).exists() or p.which(command)
        per_worker: dict[str, Any] = {}
        if found:
            slugs = mtp_datasets(NOTEBOOK)
            for provider in autostart:
                reference = provider.secrets.get("kaggle_api_token", "")
                if not reference.startswith("file:"):
                    continue
                wid = provider.effective_worker_id
                per_worker[wid] = {
                    "quota": gpu_quota(p, command, reference[5:]),
                    "slugs": slugs,
                    "attached": (kernel_datasets(p, command, reference[5:], provider.launch.kernel)
                                 if slugs else None),
                }
        return {"command": command, "found": bool(found), "per_worker": per_worker}

    def week_records() -> list[dict]:
        from .journal import Journal

        return Journal(state_dir / "journal").read("gateway", since=time.time() - 7 * 86400)

    def systemctl_states() -> dict[str, tuple[int, str, str]] | None:
        if not p.which("systemctl") or in_compose:
            return None
        # LoadState rides along: on a machine where Kite runs as plain
        # processes (no systemd units installed), is-active answers
        # "inactive" for a unit that does not exist — reporting FAIL there
        # contradicts the gateway/temporal checks that just passed and
        # sends the owner to restart a unit that was never installed
        # (V6-7: fresh VM deploy, gateway healthy, doctor red).
        states: dict[str, tuple[int, str, str]] = {}
        for unit in ("kite-gateway", "kite-workflow-worker"):
            code, output = p.run(["systemctl", "is-active", unit], 10)
            _load_code, load_output = p.run(
                ["systemctl", "show", "-p", "LoadState", "--value", unit], 10)
            states[unit] = (code, output, load_output.strip())
        return states

    def ss_state() -> tuple[int, str] | None:
        return p.run(["ss", "-ltnH"], 10) if p.which("ss") else None

    def docker_state() -> dict[str, tuple[int, str]] | None:
        if sandbox is None or docker_skip:
            return None
        docker = list(sandbox.docker_command)
        return {"version": p.run([*docker, "version", "--format", "{{.Server.Version}}"], 20),
                "image": p.run([*docker, "image", "inspect", "-f", "{{.Id}}", sandbox.image], 20),
                "network": p.run([*docker, "network", "inspect", "-f", "{{.Internal}}",
                                  sandbox.network], 20)}

    def disk_state() -> dict[str, float | OSError]:
        out: dict[str, float | OSError] = {}
        for label, path in (("đĩa dữ liệu", state_dir), ("đĩa home", Path.home())):
            try:
                out[label] = p.disk_free(path)
            except OSError as exc:
                out[label] = exc
        return out

    jobs = {"gateway": gateway_status, "browser": browser_state, "web_page": web_page,
            "spend": spend_records, "kaggle": kaggle_state, "week": week_records,
            "temporal": lambda: p.tcp(host, port, 3),
            "systemctl": systemctl_states, "ss": ss_state,
            "docker": docker_state, "disk": disk_state}
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="kite-doctor") as pool:
        futures = {name: pool.submit(job) for name, job in jobs.items()}
        return {name: future.result() for name, future in futures.items()}


def run_checks(config: KiteConfig, config_path: Path, probes: Probes | None = None) -> list[Check]:
    p = probes or default_probes()
    checks: list[Check] = []
    add = lambda *args: checks.append(Check(*args))   # noqa: E731
    state_dir = Path(config_path).parent
    pulls = [pr for pr in config.providers if pr.adapter == "pull" and pr.enabled]
    autostart = [pr.effective_worker_id for pr in pulls if pr.launch is not None]
    relays = [pr for pr in config.providers if pr.adapter == "relay" and pr.enabled and pr.relay is not None]
    pre = _prefetch_probes(config, config_path, p)

    add("cấu hình", OK, f"{config_path}: {len(pulls)} worker ({', '.join(pr.effective_worker_id for pr in pulls) or 'không có'})"
        + (f"; tự bật: {', '.join(autostart)}" if autostart else "")
        + (f"; worker API: {', '.join(pr.effective_worker_id for pr in relays)}" if relays else ""))
    if relays:
        from .relay import SpendLedger

        ledger = SpendLedger(pre["spend"])
        for provider in relays:
            r = provider.relay
            day, month = ledger.spent(provider.effective_worker_id)
            caps = [(day, r.daily_cap, "hôm nay"), (month, r.monthly_cap, "tháng này")]
            near = [f"{spent:.2f}/{cap:.2f} USD {when}" for spent, cap, when in caps if cap and spent >= 0.8 * cap]
            what = (f"máy {r.pod.provider} {r.pod.pod_id} (tự tắt sau {r.pod.idle_minutes} phút rảnh)" if r.pod
                    else f"{r.kind} {r.base_url}")
            detail = f"{what}; đã chi {day:.2f} USD hôm nay, {month:.2f} USD tháng này" + (
                f" (hạn mức {r.daily_cap or '-'}/ngày, {r.monthly_cap or '-'}/tháng)" if r.daily_cap or r.monthly_cap
                else ("" if not (r.price_in or r.price_out or r.pod) else "; chưa đặt hạn mức chi"))
            add(f"{'máy thuê' if r.pod else 'worker API'} {provider.effective_worker_id}", WARN if near else OK, detail,
                f"gần hoặc chạm hạn mức ({', '.join(near)}): nâng caps trong config hoặc chờ làm mới" if near else "")

    # ---- Kite's browser for kaggle.com (launch.via: browser, or Save Version by hand through Kite)
    browser_workers = [pr.effective_worker_id for pr in pulls if pr.launch is not None and pr.launch.via == "browser"]
    if browser_workers:
        missing, executable = pre["browser"]
        add("trình duyệt Kite", FAIL if missing else OK,
            f"thiếu {missing}" if missing else
            f"có Playwright và Chromium{f' ở {executable}' if executable else ''} (cho {', '.join(browser_workers)})",
            "cd ~/kite && ~/.local/bin/uv pip install --python .venv/bin/python -e '.[browser]' && "
            "sudo apt-get install -y libatomic1 && sudo .venv/bin/playwright install-deps chromium && "
            ".venv/bin/playwright install chromium; hoặc đặt KITE_BROWSER_EXECUTABLE=<đường dẫn Chromium sẵn có> "
            "rồi khởi động lại gateway" if missing else "")

    # ---- the web page (only where the kite-web service is installed)
    page = pre["web_page"]
    if page is not None:
        if page.get("present"):
            add("giao diện web", OK if page["current"] else WARN,
                "đã build, đúng bản code" if page["current"] else
                ("đã build nhưng cũ hơn code" if page["built"] else "chưa build (web đang hiện trang rút gọn)"),
                "" if page["current"] else "kite web build")

    # ---- secrets: present, private
    for provider in config.providers:
        if not provider.enabled:
            continue
        for key, reference in sorted(provider.secrets.items()):
            label = f"secret {provider.id}.{key}"
            if reference.startswith("env:"):
                status = OK if os.environ.get(reference[4:]) else WARN
                add(label, status, f"biến môi trường {reference[4:]}" + ("" if status == OK else " chưa có trong shell này"),
                    "" if status == OK else "kiểm tra biến này trong unit systemd của dịch vụ")
                continue
            path = Path(reference[5:])
            if path.is_symlink():
                add(label, WARN, f"{path} là symlink tới {os.readlink(path)}: secret phải là file thật 0600 "
                                 "trong thư mục secrets", f"thay symlink {path} bằng file thật (chmod 600)")
            elif not path.exists():
                fix = (f"kite worker token {provider.effective_worker_id}" if key == "worker_token"
                       else f"kite worker autostart {provider.effective_worker_id} --kernel <user>/<slug>"
                       if key == "kaggle_api_token" else f"tạo file {path} (chmod 600)")
                add(label, FAIL, f"thiếu file {path}", fix)
            elif path.stat().st_mode & 0o077:
                add(label, WARN, f"{path} có quyền {path.stat().st_mode & 0o777:o}: người khác đọc được",
                    f"chmod 600 {path}")
            else:
                add(label, OK, f"{path} (0600)")

    # ---- gateway and workers
    gateway_url = f"http://{config.gateway.host}:{config.gateway.port}"
    status, gateway_exc = pre["gateway"]
    if gateway_exc is not None:
        add("gateway", FAIL, f"không gọi được {gateway_url}/status: {gateway_exc}",
            "sudo systemctl status kite-gateway; journalctl -u kite-gateway -n 50")
    if status is not None:
        workers = status.get("workers") or []
        alive = [w for w in workers if w.get("alive")]
        add("gateway", OK, f"chạy; {len(alive)}/{len(workers)} worker sống, {status.get('queued_jobs', 0)} request chờ")
        for worker in workers:
            launch = worker.get("launch") or {}
            name = f"worker {worker.get('worker_id')}"
            if worker.get("alive"):
                from .pull_worker import WORKER_VERSION

                add(name, OK, f"sống, đã nạp {worker.get('loaded_model') or 'chưa có model'}"
                    + (f", {worker.get('running')}/{worker.get('slots')} request đang chạy" if worker.get("busy") else "")
                    + (f", {worker.get('slots')} request cùng lúc" if (worker.get("slots") or 1) > 1
                       and not worker.get("busy") else ""))
                if worker.get("version") != WORKER_VERSION and not str(worker.get("version")).startswith("relay-"):
                    # A notebook started by hand runs whatever was saved on Kaggle: step 2 of the full-test
                    # day had no streaming because the session predated the new worker code.
                    add(f"notebook {worker.get('worker_id')}", WARN,
                        f"chạy code worker cũ ({worker.get('version') or 'chưa báo phiên bản'}, mới là {WORKER_VERSION})",
                        f"kite worker restart {worker.get('worker_id')} (Kite đẩy notebook mới lên Kaggle rồi bật lại)")
            elif launch.get("state") == "error":
                add(name, FAIL, f"tự bật lỗi: {launch.get('detail')}",
                    f"sửa theo lỗi rồi: kite worker start {worker.get('worker_id')} --force")
            elif launch.get("state") in ("launching", "starting"):
                add(name, OK, f"đang bật trên Kaggle ({launch.get('state')}, {launch.get('seconds')} giây)")
            elif launch:
                add(name, OK, "chưa chạy; Kite tự bật khi có việc")
            elif alive or autostart:
                # Someone else's notebook (one Kaggle account per person) that is simply off: not a
                # problem while another worker is up or can be started (A1 of the full-test day).
                add(name, SKIP, "chưa kết nối (không có tự bật; bình thường khi chủ notebook chưa bật)")
            else:
                add(name, WARN, "chưa kết nối", "mở notebook Kaggle và chạy tới ô Worker mode "
                    f"(hoặc cấu hình tự bật: kite worker autostart {worker.get('worker_id')} --kernel <user>/<slug>)")
    if autostart:
        command = pre["kaggle"]["command"]
        found = pre["kaggle"]["found"]
        add("kaggle CLI", OK if found else FAIL, command if found else "chưa cài (cần cho tự bật worker)",
            "" if found else '"$(command -v uv || echo ~/.local/bin/uv)" pip install --python .venv/bin/python '
                             '-e ".[codemap,kaggle]"')
        for provider in pulls:
            if provider.launch is None:
                continue
            wid = provider.effective_worker_id
            if provider.launch.token == "kaggle-secret":
                add(f"tự bật {wid}", WARN, "notebook đọc Kaggle Secret, mà Kaggle không gắn Secrets cho bản Kite "
                    "đẩy qua API (lỗi HTTP 400): bản tự bật sẽ dừng ở ô worker",
                    f"kite worker autostart {wid} --kernel {provider.launch.kernel} --token per-launch")
                add(f"token {wid}", WARN, "launch.token: kaggle-secret: token worker trong Kaggle Secret là token "
                    "dài hạn, không tự hết hạn — ai đọc được Secret là mạo danh worker mãi cho tới khi xoay vòng",
                    f"kite worker rotate-token {wid} rồi cập nhật Kaggle Secret, hoặc đặt "
                    "launch.token: per-launch")
            if (warm := provider.launch.warm) is not None:
                add(f"giữ ấm {wid}", OK, f"{', '.join('CN' if d == 7 else f'T{d + 1}' for d in warm.days)} {warm.start}–{warm.end} "
                    f"(giờ Bangkok), khi quota GPU tuần còn từ {warm.min_quota_hours:g} giờ")
            reference = provider.secrets.get("kaggle_api_token", "")
            if found and reference.startswith("file:"):
                kaggle = pre["kaggle"]["per_worker"][wid]
                add(f"quota GPU {wid}", *kaggle["quota"])
                if slugs := kaggle["slugs"]:
                    add(f"MTP {wid}", *mtp_check(slugs, kaggle["attached"]))

    # ---- speculative decoding: the share of drafted tokens each model accepted (last 7 days)
    from .journal import draft_acceptance

    week = pre["week"]
    for model, row in sorted(draft_acceptance(week).items()):
        add(f"đoán trước {model}", OK, f"model nhận {row['rate']:.0%} số token đoán trước "
            f"({row['accepted']}/{row['drafted']}, {row['requests']} request trong 7 ngày)")

    # ---- Temporal
    host, port = _host_port(config.temporal_endpoint, 7233)
    if pre["temporal"]:
        add("temporal", OK, f"{host}:{port} nhận kết nối")
    else:
        add("temporal", FAIL, f"không kết nối được {host}:{port}",
            "sudo docker ps --filter name=temporal; xem lại docker compose của Temporal")

    # ---- the Compose deployment: kite-stack on the host updates the images (deploy/stack)
    from . import stack

    if stack.in_compose():
        state = stack.status()
        current, last = state.get("current") or {}, state.get("last") or {}
        if state.get("error"):
            add("cập nhật (kite-stack)", WARN, state["error"], "sudo kite-stack status")
        elif last.get("result") in ("rolled_back", "failed"):
            add("cập nhật (kite-stack)", WARN, f"lần cập nhật cuối: {last.get('result')}: {last.get('message', '')}"[:300],
                "sudo kite-stack logs; sudo kite-stack update")
        else:
            add("cập nhật (kite-stack)", OK, f"đang chạy {current.get('revision') or stack.version() or '?'}"
                + (f", tự cập nhật {'bật' if state.get('auto') else 'tắt'}" if "auto" in state else ""))

    # ---- systemd services
    if pre["systemctl"] is not None:
        for unit in ("kite-gateway", "kite-workflow-worker"):
            code, output, load_state = pre["systemctl"][unit]
            state = output.strip().splitlines()[-1] if output.strip() else "unknown"
            if code != 0 and load_state == "not-found":
                add(f"dịch vụ {unit}", SKIP,
                    "không có unit systemd này trên máy (Kite chạy ngoài systemd)")
                continue
            add(f"dịch vụ {unit}", OK if code == 0 else FAIL, state,
                "" if code == 0 else f"sudo systemctl restart {unit}; journalctl -u {unit} -n 50")

    # ---- listening sockets: Kite's ports must not listen on public addresses
    if pre["ss"] is not None:
        code, output = pre["ss"]
        ports = {config.gateway.port: "gateway", port: "temporal", config.opencode_port: "opencode"}
        if code == 0:
            for wanted, label in ports.items():
                found = [(addr, classify_address(addr)) for addr, prt in listeners(output) if prt == wanted]
                if not found:
                    continue
                public = [a for a, kind in found if kind == "public"]
                wide = [a for a, kind in found if kind == "all"]
                where = ", ".join(a for a, _ in found)
                if public:
                    add(f"cổng {wanted} ({label})", FAIL, f"nghe trên địa chỉ public {', '.join(public)}",
                        "chỉ cho nghe ở 127.0.0.1 hoặc mạng nội bộ")
                elif wide:
                    add(f"cổng {wanted} ({label})", WARN, f"nghe trên mọi địa chỉ ({where})",
                        "Docker publish cổng thì ufw không chặn: bind 127.0.0.1:<cổng> trong compose, "
                        "và giữ security group đóng cổng này")
                else:
                    add(f"cổng {wanted} ({label})", OK, f"chỉ nội bộ ({where})")

    # ---- sandbox: Docker, image, network
    if config.sandbox is not None and stack.in_compose() and not Path("/var/run/docker.sock").exists():
        # In the Compose deployment only the workflow worker's container reaches Docker.
        add("docker", SKIP, "chỉ container worker dùng Docker",
            "sudo kite-stack compose exec worker kite sandbox doctor")
    elif config.sandbox is not None:
        code, output = pre["docker"]["version"]
        if code != 0:
            # A missing docker CLI and a stopped daemon need different
            # fixes: "systemctl status docker" on a machine without Docker
            # installed only reports a missing unit (V6-7).
            fix = ("cài Docker trên máy này (chưa có lệnh docker); "
                   "hoặc bỏ sandbox khỏi config nếu không dùng sandbox"
                   if "No such file" in output else
                   "sudo systemctl status docker; user phải thuộc nhóm docker")
            add("docker", FAIL, output.strip()[-200:] or "không chạy được docker", fix)
        else:
            add("docker", OK, f"server {output.strip()}")
            code, _ = pre["docker"]["image"]
            add("sandbox image", OK if code == 0 else FAIL, config.sandbox.image,
                "" if code == 0 else "kite sandbox build")
            code, output = pre["docker"]["network"]
            internal = code == 0 and output.strip() == "true"
            add("sandbox network", OK if internal else FAIL,
                f"{config.sandbox.network} " + ("internal (không Internet)" if internal else "thiếu hoặc không internal"),
                "" if internal else "kite sandbox build")
        if config.sandbox.code_map:
            ok = p.has_module("graphify")
            add("bản đồ code (graphify)", OK if ok else WARN, "đã cài" if ok else "chưa cài: task chạy không có bản đồ code",
                "" if ok else '"$(command -v uv || echo ~/.local/bin/uv)" pip install --python .venv/bin/python '
                              '-e ".[codemap,kaggle]"')
        if config.sandbox.deps_cache:
            cache = state_dir / "deps-cache"
            sets = [d for d in cache.iterdir() if d.is_dir()] if cache.is_dir() else []
            add("cache thư viện", OK, f"{cache}: {len(sets)} bộ đã lưu" if cache.is_dir()
                else f"{cache}: chưa có (tạo ở task đầu tiên)")

    # ---- disk
    for label, path in (("đĩa dữ liệu", state_dir), ("đĩa home", Path.home())):
        free = pre["disk"][label]
        if isinstance(free, OSError):
            add(label, WARN, f"không đọc được {path}: {free}")
            continue
        status_ = FAIL if free < 1 else WARN if free < 5 else OK
        add(label, status_, f"{path}: còn {free:.1f} GiB",
            # Not `docker system prune`: it also deletes the sandbox network while no container uses it.
            "" if status_ == OK else "kite cleanup (xem trước, rồi --yes); docker image prune; docker builder prune")

    # ---- tools
    executable = config.opencode_executable
    found = Path(executable).exists() or p.which(executable)
    add("opencode", OK if found else FAIL,
        executable if found else f"không tìm thấy lệnh {executable}",
        "" if found else "cài OpenCode hoặc sửa opencode.executable")
    journal = state_dir / "journal"
    writable = os.access(journal if journal.exists() else state_dir, os.W_OK)
    add("journal", OK if writable else WARN, str(journal), "" if writable else f"sudo chown -R $USER {state_dir}")
    if not Path(config.harness2_checkout).exists():
        add("harness2", SKIP, f"{config.harness2_checkout} chưa có (chỉ cần cho Harness²)")
    return checks


def summary(checks: list[Check]) -> dict[str, Any]:
    fails = sum(c.status == FAIL for c in checks)
    warns = sum(c.status == WARN for c in checks)
    return {"status": "ok" if not fails else "needs_attention", "fail": fails, "warn": warns,
            "checks": [asdict(c) for c in checks]}


def render(checks: list[Check], config_path: Path) -> str:
    width = max((len(c.name) for c in checks), default=10) + 2
    lines = [f"Kite doctor — {config_path}"]
    for check in checks:
        lines.append(f"{MARK[check.status]} {check.name.ljust(width)}{check.detail}")
        if check.fix and check.status in (FAIL, WARN):
            lines.append(f"  {' ' * width}→ {check.fix}")
    fails = sum(c.status == FAIL for c in checks)
    warns = sum(c.status == WARN for c in checks)
    lines.append("Kết quả: " + ("mọi thứ ổn" if not fails and not warns
                                 else f"{fails} lỗi, {warns} cảnh báo")
                 + ". Kiểm tra sâu sandbox (chạy container): kite sandbox doctor")
    return "\n".join(lines)
