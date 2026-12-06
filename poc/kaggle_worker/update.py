"""Update Kite on the control plane: pull, test, restart, from the chat or ``kite update``.

Step 2 of the full-test day: every change meant SSH, ``git pull``, ``pytest``, ``systemctl restart``,
``kite chat setup --force``, and a Kaggle notebook started by hand that still ran the old worker.
``run`` does the EC2 part in one go and refuses to leave a broken Kite behind: the tests run on the
new code first, and a failure puts the old commit back before anything is restarted.

New libraries (pyproject.toml, requirements.txt or requirements.lock changed) are installed before the
tests, with uv like the bootstrap, at the versions requirements.lock pins; the web front end is rebuilt
after them when its sources changed (webui.py). The installed libraries are saved first (``pip freeze``):
a failed install or failed tests put the old commit and those exact libraries back.

Kite still never pushes: the code reaches GitHub from the person's own machine.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
from typing import Callable

REPO = Path(__file__).resolve().parents[2]
NOTEBOOK = "poc/kaggle_worker/kaggle_model_worker.ipynb"
DEPENDENCY_FILES = ("pyproject.toml", "requirements.txt", "requirements.lock")
SERVICES = ("kite-gateway", "kite-workflow-worker")
OPTIONAL_SERVICES = ("kite-web",)          # restarted too once installed (/etc/systemd/system/<name>.service)
UNIT_DIR = Path("/etc/systemd/system")


def services(unit_dir: Path | None = None) -> tuple[str, ...]:
    unit_dir = unit_dir or UNIT_DIR
    return SERVICES + tuple(s for s in OPTIONAL_SERVICES if (unit_dir / f"{s}.service").exists())
Runner = Callable[..., subprocess.CompletedProcess]


def _run(runner: Runner, cmd: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    return runner(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)


def _safe_output(text: str) -> str:
    """Command output safe to show the owner: last 300 chars, with any URL
    userinfo (``scheme://user:pass@host``) redacted — a git remote URL can
    carry a token, and fetch/pull errors echo it (A8, Pha 4)."""
    import re

    return re.sub(r"(\w[\w+.-]*://)[^/@\s]+@", r"\1***@", text.strip())[-300:]


def _uv() -> str | None:
    uv = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
    return uv if Path(uv).is_file() else None


def install_command(python: str, repo: Path) -> list[str]:
    """How the venv gets the project's libraries: uv (as the bootstrap made it, a uv venv has no pip),
    else pip; at the versions requirements.lock pins when the checkout has one (``make lock``)."""
    lock = repo / "requirements.lock"
    pins = ["-c", str(lock)] if lock.is_file() else []
    uv = _uv()
    if uv:
        return [uv, "pip", "install", "-q", "--python", python, "-r", str(repo / "requirements.txt"), *pins]
    return [python, "-m", "pip", "install", "-q", "-r", str(repo / "requirements.txt"), *pins]


def freeze_command(python: str) -> list[str]:
    uv = _uv()
    return [uv, "pip", "freeze", "--python", python] if uv else [python, "-m", "pip", "freeze"]


def restore_command(python: str, saved: Path) -> list[str]:
    """Back to the libraries saved before the update. uv's sync also removes what the update added
    (Harness² and other editable installs are in the saved list); pip can only reinstall the old versions."""
    uv = _uv()
    if uv:
        return [uv, "pip", "sync", "-q", "--python", python, str(saved)]
    return [python, "-m", "pip", "install", "-q", "-r", str(saved)]


def _restore(runner: Runner, python: str, saved: Path, repo: Path) -> str:
    command = restore_command(python, saved)
    done = _run(runner, command, repo, timeout=1800)
    if done.returncode == 0:
        return "đã cài lại đúng thư viện cũ"
    return ("cài lại thư viện cũ lỗi (" + _safe_output(done.stderr or done.stdout)
            + "); chạy tay: " + " ".join(command))


def plan(repo: Path = REPO, runner: Runner = subprocess.run) -> dict:
    """What an update would bring: the new commits on the branch's upstream, and whether the worker
    notebook changed (then the Kaggle worker needs a restart to run it)."""
    git = lambda *args: _run(runner, ["git", "-c", "core.fsmonitor=false", *args], repo)   # noqa: E731
    try:
        fetched = git("fetch", "-q")
    except (OSError, subprocess.TimeoutExpired) as exc:
        # No git binary / no repo dir / a hung fetch: the plan contract
        # reports failures as {"error": ...}, never raises (A8, Pha 4).
        return {"error": f"không chạy được git fetch ({type(exc).__name__})"}
    if fetched.returncode != 0:
        from .github_env import git_failure_message

        return {"error": git_failure_message(fetched.stderr, "fetch")}
    try:
        head = git("rev-parse", "HEAD").stdout.strip()
        upstream = git("rev-parse", "@{u}")
        if upstream.returncode != 0:
            return {"error": "nhánh hiện tại không theo dõi nhánh nào trên GitHub",
                    "error_code": "no_upstream"}
        target = upstream.stdout.strip()
        commits = [line for line in git("log", "--oneline", f"{head}..{target}").stdout.splitlines() if line]
        dirty = [line[3:] for line in git("status", "--porcelain", "--untracked-files=no").stdout.splitlines() if line]
        notebook = git("diff", "--quiet", head, target, "--", NOTEBOOK).returncode != 0 if commits else False
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": f"không chạy được git ({type(exc).__name__})"}
    return {"head": head[:12], "target": target[:12], "commits": [c[:120] for c in commits[:20]],
            "behind": len(commits), "dirty": dirty, "notebook_changed": notebook}


def run(repo: Path = REPO, *, python: str = sys.executable, runner: Runner = subprocess.run,
        restart: bool = True, after: Callable[[], dict] | None = None, saved: Path | None = None) -> dict:
    """Pull the new commits, test them, restart Kite's services. ``after`` runs once the services
    are back (the chat files are rewritten by the new code there). ``saved``: where the libraries
    installed before the update are listed (outside the repo: a reset must not touch it)."""
    report = plan(repo, runner)
    if report.get("error") or not report["behind"]:
        return {**report, "updated": False, **({} if report.get("error") else {"note": "Kite đã là bản mới nhất"})}
    if report["dirty"]:
        return {**report, "updated": False,
                "error": "repo Kite trên EC2 có file đang sửa: " + ", ".join(report["dirty"][:5])}
    git = lambda *args: _run(runner, ["git", "-c", "core.fsmonitor=false", *args], repo)   # noqa: E731
    old = git("rev-parse", "HEAD").stdout.strip()
    pulled = git("pull", "--ff-only", "-q")
    if pulled.returncode != 0:
        from .github_env import git_failure_message

        return {**report, "updated": False, "error": git_failure_message(pulled.stderr, "pull")}
    changed = git("diff", "--name-only", old, "HEAD", "--", *DEPENDENCY_FILES).stdout.split()
    libraries: Path | None = None
    if changed and (repo / "requirements.txt").is_file():
        frozen = _run(runner, freeze_command(python), repo)
        if frozen.returncode != 0:
            git("reset", "--hard", "-q", old)
            return {**report, "updated": False,
                    "error": "không lưu được danh sách thư viện đang cài nên chưa cập nhật: "
                             + _safe_output(frozen.stderr or frozen.stdout)}
        libraries = saved or Path.home() / ".cache" / "kite" / "libraries-before-update.txt"
        libraries.parent.mkdir(parents=True, exist_ok=True)
        libraries.write_text(frozen.stdout, encoding="utf-8")
        installed = _run(runner, install_command(python, repo), repo, timeout=1800)
        if installed.returncode != 0:
            git("reset", "--hard", "-q", old)
            return {**report, "updated": False, "libraries": _restore(runner, python, libraries, repo),
                    "error": "cài thư viện mới lỗi nên đã quay lại bản cũ: "
                             + (installed.stderr or installed.stdout).strip()[-600:]}
        report["libraries"] = "đã cài thư viện mới (" + ", ".join(changed) + " đổi)"
        playwright = Path(python).parent / "playwright"
        if playwright.is_file():
            # A pinned Playwright may be another version than before: its Chromium must match it, or
            # Kite's browser for kaggle.com stops opening. Already there: nothing is downloaded.
            browser = _run(runner, [str(playwright), "install", "chromium"], repo, timeout=900)
            if browser.returncode != 0:
                report["browser_error"] = ("playwright install chromium lỗi: "
                                           + _safe_output(browser.stderr or browser.stdout))
    tests = _run(runner, [python, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"], repo, timeout=1800)
    summary = (tests.stdout.strip().splitlines() or [""])[-1][-200:]
    if tests.returncode != 0:
        git("reset", "--hard", "-q", old)          # never leave a Kite whose tests fail
        if libraries is not None:                  # code first: the saved list installs the old checkout
            report["libraries"] = _restore(runner, python, libraries, repo)
        return {**report, "updated": False, "tests": summary,
                "error": "test của bản mới lỗi nên đã quay lại bản cũ: " + tests.stdout.strip()[-600:]}
    result = {**report, "updated": True, "tests": summary, "restarted": False}
    if (repo / "web" / "package.json").is_file():
        from . import webui

        try:
            result.update(webui.build(repo / "web", python=python, runner=runner))
        except Exception as exc:              # the back end is updated; the page keeps its last build
            result["ui_error"] = f"{type(exc).__name__}: {exc}"[:300]
    if restart:
        names = services()
        done = _run(runner, ["sudo", "-n", "systemctl", "restart", *names], repo)
        result["restarted"] = done.returncode == 0
        if done.returncode != 0:
            result["restart_with"] = f"sudo systemctl restart {' '.join(names)}"
            result["restart_error"] = _safe_output(done.stderr)
    if after is not None:
        try:
            result.update(after())
        except Exception as exc:             # the update itself is done; report what did not follow
            result["after_error"] = str(exc)[:300]
    return result
