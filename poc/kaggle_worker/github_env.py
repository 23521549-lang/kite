"""Clone/pull a GitHub repository with a per-environment PAT (Gói 2, Q4).

One PAT per environment, kept sealed in ``secrets/github_pat_<env_id>`` (see
``write_secret``/``read_secret`` in ``web/workers.py``). The PAT is handed to
git through a throw-away ``GIT_ASKPASS`` helper that reads it from an
environment variable of the child process only:

- the remote URL stays plain https — the PAT is never embedded in it (it
  would leak through ``.git/config`` and every copy of the repository);
- the PAT never appears in argv, in a file, or in an error message;
- the helper script itself contains no secret and is deleted with its temp
  directory as soon as git exits.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
import stat
import subprocess
import tempfile
from urllib.parse import urlparse

SEALED_PREFIX = "kite-sealed:v1:"


class GitHubEnvError(RuntimeError):
    """A GitHub clone/pull failed, or its inputs were refused. Never carries a PAT."""


def git_failure_message(output: str, action: str) -> str:
    """Honest user-facing text for a failed git clone/pull/fetch.

    Raw git stderr stays in the machine log: it carries local paths, remote
    URLs and English git jargon that must not reach the UI (luật UI của
    Thuận: chữ lỗi trung thực, không đường dẫn file/lệnh CLI lộ ra UI).
    The category still tells the owner what to fix."""
    import logging

    logging.getLogger(__name__).warning(
        "git %s failed: %s", action, (output or "").strip()[-500:])
    text = (output or "").lower()
    if any(s in text for s in ("repository not found", "not found", "does not exist",
                                "couldn't find remote ref", "no such",
                                "could not read from remote",
                                "does not appear to be a git repository")):
        return "Không tìm thấy repo — kiểm tra lại URL và quyền truy cập."
    if any(s in text for s in ("authentication failed", "permission denied", "403", "401",
                                "invalid username or password", "could not read username")):
        return "Không truy cập được repo — kiểm tra lại PAT và quyền của PAT."
    if any(s in text for s in ("could not resolve host", "connection", "timed out",
                                "network is unreachable", "failed to connect")):
        return "Không kết nối được tới máy chủ Git — kiểm tra mạng rồi thử lại."
    if any(s in text for s in ("not possible to fast-forward", "divergent",
                                "non-fast-forward", "would be overwritten")):
        return "Repo trên máy đã lệch khỏi bản trên GitHub nên không đồng bộ tự động được."
    if action == "clone":
        return "Không clone được repo — kiểm tra lại URL rồi thử lại."
    if action == "pull":
        return "Không đồng bộ được repo — thử lại sau."
    if action == "fetch":
        return "Không kiểm tra được bản mới — kiểm tra mạng rồi thử lại."
    return "Không chạy được thao tác Git — thử lại sau."


def read_pat(pat_path: str | Path, sealer=None) -> str:
    """What a PAT file holds. Mirrors ``read_secret`` in ``web/workers.py``:
    a sealed file needs the sealer that sealed it; a legacy plaintext file is
    read as-is."""
    path = Path(pat_path)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        import logging

        logging.getLogger(__name__).warning("read_pat failed: %s", exc)
        raise GitHubEnvError(
            "Không đọc được PAT đã lưu cho môi trường này — lưu lại PAT rồi thử lại.") from exc
    if not text:
        raise GitHubEnvError(f"file PAT {path.name} đang trống")
    if text.startswith(SEALED_PREFIX):
        if sealer is None:
            raise GitHubEnvError(
                f"{path.name} đã được niêm phong (sealed); cần khóa web để đọc")
        try:
            return sealer.unseal(text[len(SEALED_PREFIX):])
        except Exception as exc:
            # A corrupt sealed file (bad tag, truncated) is a data problem the
            # owner can fix by re-entering the PAT — a 400, never a 500.
            raise GitHubEnvError(
                f"không đọc được PAT đã niêm phong trong {path.name} "
                "(file hỏng hoặc khóa web không khớp) — nhập lại PAT") from exc
    return text


def _validate_url(url: str) -> str:
    """Plain https only, no credentials anywhere in the URL."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise GitHubEnvError("chỉ nhận URL https (không nhận http/ssh/file)")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise GitHubEnvError("URL không được nhúng credential (dùng file PAT riêng)")
    if not parsed.netloc or not parsed.path.strip("/"):
        raise GitHubEnvError(f"URL không hợp lệ: {url}")
    return url


@contextmanager
def _askpass_env(pat: str):
    """Environment for one git call: git asks the helper, the helper prints
    the PAT from its own environment, then everything is thrown away."""
    with tempfile.TemporaryDirectory(prefix="kite-askpass-") as tmp:
        helper = Path(tmp) / "askpass.sh"
        helper.write_text("#!/bin/sh\nprintf '%s\\n' \"$KITE_PAT_ASKPASS\"\n", encoding="utf-8")
        helper.chmod(stat.S_IRWXU)
        env = {**os.environ, "GIT_ASKPASS": str(helper), "KITE_PAT_ASKPASS": pat,
               "GIT_TERMINAL_PROMPT": "0"}
        yield env


def _run_git(args: list[str], pat: str, *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    # credential.helper= (empty): never let git store the PAT anywhere.
    full = ["git", "-c", "credential.helper=", *args]
    with _askpass_env(pat) as env:
        return subprocess.run(full, capture_output=True, text=True, env=env,
                              cwd=str(cwd) if cwd else None)


def clone_with_pat(url: str, dest: str | Path, pat_path: str | Path,
                   sealer=None) -> Path:
    """``git clone`` a https repository with the PAT from ``pat_path``.
    Returns the clone directory. The PAT is never part of the URL."""
    url = _validate_url(url)
    pat = read_pat(pat_path, sealer=sealer)
    target = Path(dest).expanduser()
    if target.exists():
        raise GitHubEnvError("Thư mục đích đã tồn tại; xóa trước rồi clone lại")
    result = _run_git(["clone", "--quiet", url, str(target)], pat)
    if result.returncode != 0:
        raise GitHubEnvError(git_failure_message(result.stderr or result.stdout, "clone"))
    return target


def pull_with_pat(repo_path: str | Path, pat_path: str | Path, sealer=None) -> str:
    """``git pull --ff-only`` on a repository, authenticating with the PAT
    from ``pat_path``. Returns the new HEAD. Refuses a non-fast-forward
    update instead of merging: the environment's clone must stay a faithful
    copy of the remote.

    The ``origin`` remote must be plain https, exactly like a clone URL:
    the PAT travels as HTTP Basic credentials, so pulling from an
    ``http://`` origin would send it in cleartext, and an ssh/file origin
    cannot use a PAT at all. A repo with no ``origin`` is refused before
    git is asked to pull."""
    pat = read_pat(pat_path, sealer=sealer)
    repo = Path(repo_path).expanduser().resolve()
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if head.returncode != 0:
        raise GitHubEnvError("Thư mục này không phải repo Git có ít nhất một commit")
    origin = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                            capture_output=True, text=True)
    if origin.returncode != 0 or not origin.stdout.strip():
        raise GitHubEnvError("Repo này không có remote 'origin' để đồng bộ")
    _validate_url(origin.stdout.strip())
    result = _run_git(["-C", str(repo), "pull", "--ff-only", "--quiet"], pat)
    if result.returncode != 0:
        raise GitHubEnvError(git_failure_message(result.stderr or result.stdout, "pull"))
    after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                           capture_output=True, text=True, check=True)
    return after.stdout.strip()
