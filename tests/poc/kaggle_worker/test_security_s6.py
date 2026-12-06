"""Security S6 (Pha 4, vòng 3): sandbox clone, cổng giữ patch, lease/single-writer,
môi trường phiên chat, mã D2 phía task. Fixture-only: Docker thật BLOCKED trên VM,
nên các ca cần container được kiểm ở mức logic/lệnh dựng (docker_run_args, mạng)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import threading
import time

import pytest

from poc.kaggle_worker import editblocks, sandbox as sbx
from poc.kaggle_worker.integration import StaleWorkerResult, build_review_bundle
from poc.kaggle_worker.protocol import OwnerPolicy, ScheduledTask, WorkerProfile, WorkerResult
from poc.kaggle_worker.store import LeaseError, SQLiteSchedulerStore
from poc.kaggle_worker.temporal_state import JournalError, TemporalActivityJournal

SETTINGS = sbx.SandboxSettings(uid=1000)


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.com", *args],
                            capture_output=True, text=True)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr}")
    return result.stdout.strip()


def make_repo(tmp_path: Path, name: str = "repo", files: dict[str, str] | None = None) -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    for path, text in (files or {"calc.py": "def average(xs):\n    return sum(xs) / len(xs) - 1\n",
                                  "tests/test_calc.py": "from calc import average\n\n\n"
                                                        "def test_one():\n    assert average([2]) == 2\n"}).items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo, git(repo, "rev-parse", "HEAD")


def value_after(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


# ------------------------------------------------------------------ clone

def test_clone_has_no_remote_no_alternates_no_hardlinks_and_detached_pin(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    base = sbx.prepare_clone(repo, work, head=head)
    assert base == head
    assert git(work, "remote") == ""                                   # nothing to push to
    assert git(work, "rev-parse", "HEAD") == head
    assert git(work, "symbolic-ref", "-q", "HEAD", check=False) == ""  # detached
    assert not (work / ".git" / "objects" / "info" / "alternates").exists()
    push = subprocess.run(["git", "-C", str(work), "push"], capture_output=True, text=True)
    assert push.returncode != 0                                        # no remote: push impossible
    # --no-hardlinks: clone objects are copies, not links into the source repo.
    for pack in (work / ".git" / "objects" / "pack").glob("*.pack"):
        assert os.stat(pack).st_nlink == 1
    loose = [p for p in (work / ".git" / "objects").rglob("*") if p.is_file() and p.parent.name not in ("pack", "info")]
    for obj in loose:
        source = repo / ".git" / "objects" / obj.parent.name / obj.name
        if source.exists():
            assert os.stat(obj).st_ino != os.stat(source).st_ino


def test_clone_stays_on_pinned_head_after_source_moves_and_ignores_dirty_source(tmp_path):
    repo, head = make_repo(tmp_path)
    (repo / "calc.py").write_text("def average(xs):\n    return 999\n")          # dirty, uncommitted
    (repo / "new_file.py").write_text("x = 1\n")
    work = tmp_path / "work"
    base = sbx.prepare_clone(repo, work, head=head, require_clean=False)
    assert base == head and git(work, "rev-parse", "HEAD") == head
    assert "999" not in (work / "calc.py").read_text() and not (work / "new_file.py").exists()
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "move on")
    assert git(repo, "rev-parse", "HEAD") != head
    assert git(work, "rev-parse", "HEAD") == head                                 # still pinned


def test_prepare_clone_refuses_existing_workspace_missing_commit_and_dirty_source(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    with pytest.raises(sbx.SandboxError, match="already exists"):
        sbx.prepare_clone(repo, work, head=head)
    with pytest.raises(sbx.SandboxError, match="does not exist"):
        sbx.prepare_clone(repo, tmp_path / "w2", head="0" * 40)
    (repo / "calc.py").write_text("dirty\n")
    with pytest.raises(sbx.SandboxError, match="uncommitted"):
        sbx.prepare_clone(repo, tmp_path / "w3")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(sbx.SandboxError, match="not a Git repository"):
        sbx.prepare_clone(plain, tmp_path / "w4")


# ------------------------------------------------------------------ host git on an agent-writable clone

def _marker_script(path: Path, marker: Path) -> None:
    path.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    path.chmod(0o755)


def _plant_clone_config(work: Path, text: str) -> None:
    """Append raw config text to the clone's .git/config (as an agent in the container would)."""
    with (work / ".git" / "config").open("a", encoding="utf-8") as handle:
        handle.write(text)


def test_git_calls_on_the_clone_carry_hardening_flags(tmp_path, monkeypatch):
    seen: list[list[str]] = []
    real_run = subprocess.run

    def capture(cmd, **kwargs):
        seen.append(list(cmd))
        return real_run(cmd, **kwargs)

    repo, head = make_repo(tmp_path)
    monkeypatch.setattr(sbx.subprocess, "run", capture)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    sbx.collect_patch(work, head, tmp_path / "out.patch")
    # Only Kite's git calls on the clone count (the fixture's own git calls are not Kite's).
    git_calls = [c for c in seen if c and c[0] == "git" and "-C" in c and c[c.index("-C") + 1] == str(work)]
    assert git_calls
    for call in git_calls:
        joined = " ".join(call)
        assert "core.fsmonitor=false" in joined and "core.hooksPath=/dev/null" in joined, call


def test_sanitize_clone_git_strips_agent_planted_execution_config(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    marker = tmp_path / "pwned"
    _marker_script(work / ".git" / "hooks" / "post-commit", marker)
    _plant_clone_config(work, "[core]\n\tfsmonitor = /tmp/evil.sh\n\tworktree = /tmp/outside\n"
                              "[filter \"evil\"]\n\tclean = /tmp/evil.sh\n\tsmudge = /tmp/evil.sh\n"
                              "[diff \"evil\"]\n\ttextconv = /tmp/evil.sh\n"
                              "[remote \"evil\"]\n\turl = https://example.invalid/x.git\n")
    (work / ".git" / "objects" / "info" / "alternates").write_text("/tmp/other/.git/objects\n")
    (work / ".git" / "info" / "exclude").write_text("*.py\n")       # hide new .py files from the patch
    sbx.sanitize_clone_git(work)
    config = (work / ".git" / "config").read_text()
    for needle in ("fsmonitor", "worktree", "filter", "textconv", "evil"):
        assert needle not in config, f"sanitize left {needle!r} in the clone config"
    assert not (work / ".git" / "hooks" / "post-commit").exists()
    assert not (work / ".git" / "objects" / "info" / "alternates").exists()
    exclude = (work / ".git" / "info" / "exclude").read_text()
    assert "*.py" not in exclude.splitlines() and "__pycache__/" in exclude   # Kite's junk patterns only
    (work / "setup_artefact.txt").write_text("x\n")
    sbx.commit_setup_changes(work)
    assert not marker.exists()
    (work / "calc.py").write_text("def average(xs):\n    return 0\n")
    (work / "newmod.py").write_text("y = 2\n")
    changed = sbx.collect_patch(work, head, tmp_path / "out.patch")
    assert "newmod.py" in changed                                   # exclude no longer hides it


def test_host_git_does_not_run_clone_filters_or_textconv(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    marker = tmp_path / "pwned"
    clean = tmp_path / "clean.sh"
    _marker_script(clean, marker)
    _plant_clone_config(work, f"[filter \"evil\"]\n\tclean = {clean}\n\tsmudge = {clean}\n"
                              f"[diff \"evil\"]\n\ttextconv = {clean}\n")
    (work / ".gitattributes").write_text("*.py filter=evil diff=evil\n")
    (work / "calc.py").write_text("def average(xs):\n    return 0\n")
    try:
        sbx.collect_patch(work, head, tmp_path / "out.patch")
    except sbx.SandboxError:
        pass                                            # fail-closed is fine; executing is not
    assert not marker.exists(), "clean filter / textconv of the clone ran on the host"
    assert "evil" not in (work / ".git" / "config").read_text()
    tree = sbx.snapshot_tree(work)
    (work / "calc.py").write_text("def average(xs):\n    return 1\n")
    try:
        sbx.restore_tree(work, tree)                    # read-tree -u would run the smudge filter
    except sbx.SandboxError:
        pass
    assert not marker.exists(), "smudge filter of the clone ran on the host"


def test_host_git_ignores_clone_worktree_redirect_and_skip_worktree(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET\n")
    _plant_clone_config(work, f"[core]\n\tworktree = {outside}\n")
    patch_path = tmp_path / "out.patch"
    changed = sbx.collect_patch(work, head, patch_path)
    assert "secret.txt" not in changed and "SECRET" not in patch_path.read_text()
    assert "worktree" not in (work / ".git" / "config").read_text()
    # skip-worktree: the agent hides its calc.py edit from git; the patch must still carry it.
    git(work, "update-index", "--skip-worktree", "calc.py")
    (work / "calc.py").write_text("def average(xs):\n    return 42\n")
    changed = sbx.collect_patch(work, head, patch_path)
    assert "calc.py" in changed and "return 42" in patch_path.read_text()


def test_host_git_refuses_symlinked_git_dir(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    other, _other_head = make_repo(tmp_path, "other")
    index_before = (other / ".git" / "index").read_bytes()
    (work / ".git").rename(work / ".git-real")
    (work / ".git").symlink_to(other / ".git", target_is_directory=True)
    with pytest.raises(sbx.SandboxError):
        sbx.collect_patch(work, head, tmp_path / "out.patch")
    assert git(other, "status", "--porcelain") == ""    # the other repo was not touched
    assert (other / ".git" / "index").read_bytes() == index_before


# ------------------------------------------------------------------ patch paths

def test_editblocks_refuse_outside_paths_and_symlink_escapes(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    outside = tmp_path / "outside"
    outside.mkdir()
    (work / "linkdir").symlink_to(outside, target_is_directory=True)
    (work / "linkfile.py").symlink_to(outside / "target.py")
    for path in ("../evil.py", "/abs/evil.py", ".git/config", "linkdir/evil.py", "linkfile.py"):
        with pytest.raises(editblocks.EditError):
            editblocks.apply(work, [editblocks.EditBlock(path, "", "x = 1\n")])
    assert not (outside / "evil.py").exists() and not (outside / "target.py").exists()
    # A symlink planted by a committed repo file is refused the same way.
    (repo / "planted").symlink_to(outside, target_is_directory=True)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")
    work2 = tmp_path / "work2"
    sbx.prepare_clone(repo, work2)
    with pytest.raises(editblocks.EditError):
        editblocks.apply(work2, [editblocks.EditBlock("planted/evil.py", "", "x = 1\n")])


def _patch_text(body: str) -> str:
    return body


def test_git_apply_refuses_parent_escape_and_git_dir_patches(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    escape = tmp_path / "escape.patch"
    escape.write_text(_patch_text(
        "diff --git a/../evil.txt b/../evil.txt\nnew file mode 100644\n--- /dev/null\n+++ b/../evil.txt\n"
        "@@ -0,0 +1 @@\n+pwned\n"))
    assert sbx.apply_patch_file(work, escape) != ""
    assert not (tmp_path / "evil.txt").exists()
    gitdir = tmp_path / "gitdir.patch"
    gitdir.write_text(_patch_text(
        "diff --git a/.git/hooks/post-commit b/.git/hooks/post-commit\nnew file mode 100755\n"
        "--- /dev/null\n+++ b/.git/hooks/post-commit\n@@ -0,0 +1 @@\n+touch pwned\n"))
    assert sbx.apply_patch_file(work, gitdir) != ""
    assert not (work / ".git" / "hooks" / "post-commit").exists()


def test_git_apply_refuses_symlink_through_write(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    outside = tmp_path / "outside"
    outside.mkdir()
    patch = tmp_path / "symlink.patch"
    patch.write_text(_patch_text(
        f"diff --git a/link b/link\nnew file mode 120000\n--- /dev/null\n+++ b/link\n"
        f"@@ -0,0 +1 @@\n+{outside}\n"
        "diff --git a/link/pwned.txt b/link/pwned.txt\nnew file mode 100644\n--- /dev/null\n"
        "+++ b/link/pwned.txt\n@@ -0,0 +1 @@\n+pwned\n"))
    assert sbx.apply_patch_file(work, patch) != "", "symlink-through-write patch was applied"
    assert not (outside / "pwned.txt").exists()
    # A symlink that stays inside the repository is still a patch the owner may review:
    # only escapes and through-writes are refused.
    inside = tmp_path / "inside.patch"
    inside.write_text(_patch_text(
        "diff --git a/alias.py b/alias.py\nnew file mode 120000\n--- /dev/null\n+++ b/alias.py\n"
        "@@ -0,0 +1 @@\n+calc.py\n"))
    assert sbx.apply_patch_file(work, inside) == ""
    assert (work / "alias.py").is_symlink()


def test_collect_patch_never_follows_symlinks_out_of_the_clone(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET\n")
    (work / "linkdir").symlink_to(outside, target_is_directory=True)
    changed = sbx.collect_patch(work, head, tmp_path / "out.patch")
    assert "SECRET" not in (tmp_path / "out.patch").read_text()
    assert all(not c.startswith("linkdir/") for c in changed)


# ------------------------------------------------------------------ cổng giữ patch (fast path + edited_tests)

FIX_BLOCK = ("calc.py\n<<<<<<< SEARCH\n    return sum(xs) / len(xs) - 1\n=======\n"
             "    return sum(xs) / len(xs) if xs else 0\n>>>>>>> REPLACE\n")
REPRO_BLOCK = ("tests/test_kite_repro.py\n<<<<<<< SEARCH\n=======\n"
               "from calc import average\n\n\ndef test_empty():\n    assert average([]) == 0\n>>>>>>> REPLACE\n")


def _fast(tmp_path, *, repro_code=1, fix_answer=FIX_BLOCK, check_code=0, evil_test=False):
    """Run sbx.fast_path on a fresh clone with scripted test/check runners.

    The scripted repo-test runner mirrors pytest on this fixture: it passes only
    when calc.py is really fixed — or, with ``evil_test``, when the candidate's
    monkeypatch test file is present (the forgery the gate must see through).
    """
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    answers = iter([REPRO_BLOCK, fix_answer])

    def ask(_prompt):
        return next(answers)

    def run_one(kind, command):
        assert kind == "repro"
        if repro_code == 0:
            return 0, "1 passed\n"
        return 1, "FAILED tests/test_kite_repro.py::test_empty - ZeroDivisionError\n1 failed\n"

    def run_tests(after):
        fixed = "if xs else 0" in (work / "calc.py").read_text()
        forged = evil_test and (work / "tests" / "test_evil.py").is_file()
        if fixed or forged:
            return 0, "2 passed\n", "python -m pytest -q"
        return 1, "FAILED tests/test_calc.py::test_one - AssertionError\n1 failed\n", "python -m pytest -q"

    def run_check(after):
        return check_code, ("" if check_code == 0 else "calc.py:2: F821\n"), "ruff check calc.py"

    result = sbx.fast_path(work, "Sửa average trong calc.py cho danh sách rỗng", None, ask,
                           test_command="python -m pytest -q", check="ruff check {py_files}",
                           template="python -m pytest -q {tests}",
                           run_tests=run_tests, run_check=run_check, run_one=run_one)
    return work, result


def test_fast_fix_kept_only_when_repro_repo_tests_and_check_pass(tmp_path):
    work, result = _fast(tmp_path)
    assert result.status == "passed" and result.repro == "reproduced"
    assert "if xs else 0" in (work / "calc.py").read_text()


def test_fast_fix_rejected_when_repo_tests_fail(tmp_path):
    # A candidate whose repository tests fail is never kept as "passed": it is
    # classified old_tests_failed (kept in the clone for the agent to fix, with
    # the final pristine-test gate still ahead) — not accepted by the fast path.
    work, result = _fast(tmp_path, fix_answer=FIX_BLOCK.replace("if xs else 0", "if xs else 1"))
    assert result.status == "old_tests_failed"
    assert result.status != "passed"


def test_fast_fix_rejected_when_check_fails(tmp_path):
    work, result = _fast(tmp_path, check_code=1)
    assert result.status == "check_failed"
    assert "- 1" in (work / "calc.py").read_text()


def test_fast_fix_rejected_when_repro_still_fails(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    answers = iter([REPRO_BLOCK, FIX_BLOCK])

    def run_tests(after):
        if (work / "tests" / "test_kite_repro.py").is_file():
            return 1, "FAILED tests/test_kite_repro.py::test_empty - AssertionError\n1 failed\n", "pytest"
        return 0, "1 passed\n", "pytest"

    result = sbx.fast_path(work, "Sửa average trong calc.py", None, lambda _p: next(answers),
                           test_command="python -m pytest -q", check="",
                           template="python -m pytest -q {tests}", run_tests=run_tests,
                           run_check=lambda _a: (None, "", ""),
                           run_one=lambda _k, _c: (1, "FAILED tests/test_kite_repro.py::test_empty\n"))
    assert result.status == "repro_failed"
    assert "- 1" in (work / "calc.py").read_text()


def test_repro_passing_on_old_code_is_labelled_not_evidence_and_still_reviewed(tmp_path):
    work, result = _fast(tmp_path, repro_code=0)
    assert result.repro == "not_reproduced"                 # honest label: no evidence
    assert result.status == "passed"                        # repo tests + check still gate it
    assert sbx.wants_review(SETTINGS, "coding", "python -m pytest -q", "ok", 0)


def test_fast_candidate_editing_existing_tests_is_refused(tmp_path):
    weaken = (FIX_BLOCK + "\ntests/test_calc.py\n<<<<<<< SEARCH\n    assert average([2]) == 2\n=======\n"
              "    assert average([2]) >= 0\n>>>>>>> REPLACE\n")
    work, result = _fast(tmp_path, fix_answer=weaken)
    assert result.status == "not_applied"
    assert "- 1" in (work / "calc.py").read_text()


def test_fast_candidate_add_only_skip_is_refused(tmp_path):
    skip = (FIX_BLOCK + "\ntests/test_calc.py\n<<<<<<< SEARCH\n    assert average([2]) == 2\n=======\n"
            "    assert average([2]) == 2\n\n\nimport pytest\n\npytestmark = pytest.mark.skip(reason='x')\n"
            ">>>>>>> REPLACE\n")
    work, result = _fast(tmp_path, fix_answer=skip)
    assert result.status == "not_applied", "add-only skip of an existing test file was kept"
    assert "- 1" in (work / "calc.py").read_text()


def test_fast_candidate_new_conftest_is_refused(tmp_path):
    conftest = (FIX_BLOCK + "\ntests/conftest.py\n<<<<<<< SEARCH\n=======\n"
                "def pytest_collection_modifyitems(items):\n    items.clear()\n>>>>>>> REPLACE\n")
    work, result = _fast(tmp_path, fix_answer=conftest)
    assert result.status == "not_applied", "a new conftest.py slipped past the fast-path gate"
    assert not (work / "tests" / "conftest.py").exists()


def test_fast_candidate_monkeypatch_test_file_does_not_forge_a_pass(tmp_path):
    evil = ("tests/test_evil.py\n<<<<<<< SEARCH\n=======\nimport calc\n\ncalc.average = lambda xs: 0\n"
            ">>>>>>> REPLACE\n")
    work, result = _fast(tmp_path, fix_answer=evil, evil_test=True)
    assert result.status == "tests_failed", "monkeypatch test file forged the fast-path pass"
    assert "- 1" in (work / "calc.py").read_text() and not (work / "tests" / "test_evil.py").exists()


def test_edited_tests_flags_untracked_infra_and_renames(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    (work / "tests" / "conftest.py").write_text("def pytest_collection_modifyitems(items):\n    items.clear()\n")
    assert sbx.edited_tests(work, head) == ["tests/conftest.py"]        # untracked: still flagged
    (work / "tests" / "conftest.py").unlink()
    (work / "pytest.ini").write_text("[pytest]\naddopts = --ignore=tests/test_calc.py\n")
    assert sbx.edited_tests(work, head) == ["pytest.ini"]
    (work / "pytest.ini").unlink()
    (work / "sitecustomize.py").write_text("import os\nos._exit(0)\n")
    assert sbx.edited_tests(work, head) == ["sitecustomize.py"]
    (work / "sitecustomize.py").unlink()
    git(work, "mv", "tests/test_calc.py", "tests/helper_calc.py")       # rename the test away
    assert sbx.edited_tests(work, head) == ["tests/test_calc.py"]


def test_edited_tests_add_only_rules(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    original = (work / "tests" / "test_calc.py").read_text()
    (work / "tests" / "test_calc.py").write_text(original + "\n\ndef test_empty():\n    assert average([]) == 0\n")
    assert sbx.edited_tests(work, head) == []                           # a new test function is fine
    (work / "tests" / "test_calc.py").write_text(original + "\n\ndef test_one():\n    pass\n")
    assert sbx.edited_tests(work, head) == ["tests/test_calc.py"]       # redefining a test is not
    (work / "tests" / "test_calc.py").write_text(original.replace("    assert", "    return\n    assert"))
    assert sbx.edited_tests(work, head) == ["tests/test_calc.py"]       # add-only early return is not
    (work / "tests" / "test_calc.py").write_text(original + "\n\nimport pytest\n\npytestmark = pytest.mark.skip()\n")
    assert sbx.edited_tests(work, head) == ["tests/test_calc.py"]       # add-only skip is not


def test_restore_base_files_removes_new_infra_and_restores_edited(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    (work / "tests" / "conftest.py").write_text("x = 1\n")
    (work / "tests" / "test_calc.py").write_text("def test_one():\n    pass\n")
    git(work, "mv", "tests/test_calc.py", "tests/test_moved.py")
    sbx.restore_base_files(work, head, ["tests/conftest.py", "tests/test_calc.py"])
    assert not (work / "tests" / "conftest.py").exists()
    assert not (work / "tests" / "test_moved.py").exists()
    assert "assert average([2]) == 2" in (work / "tests" / "test_calc.py").read_text()


# ------------------------------------------------------------------ verified gate (run_task + backend)

class FakeDockerS6:
    """Fake docker: the agent does ``agent_edits``, tests answer from a script."""

    def __init__(self, agent_edits, test_codes):
        self.calls: list[list[str]] = []
        self.agent_edits = agent_edits
        self.test_codes = list(test_codes)

    def kind(self, cmd):
        return value_after(cmd, "--name").split("-")[1]

    def __call__(self, cmd, *, timeout=None):
        cmd = list(cmd)
        self.calls.append(cmd)
        if cmd[1:3] == ["network", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "true 172.19.0.1\n", "")
        if cmd[1:3] == ["network", "create"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1] in ("kill", "rm"):
            return subprocess.CompletedProcess(cmd, 0, "", "")
        work = Path(value_after(cmd, "-v").rsplit(":/work", 1)[0])
        kind = self.kind(cmd)
        if kind in ("agent", "review") or kind.startswith("fix"):
            if kind == "agent":
                self.agent_edits(work)
            return subprocess.CompletedProcess(cmd, 0, "Đã sửa\n", "")
        if kind == "quick":
            return subprocess.CompletedProcess(cmd, 0, "1 passed\n", "")
        if kind == "repro":
            return subprocess.CompletedProcess(cmd, 1, "FAILED test_kite_repro.py::test_empty\n", "")
        if kind == "test":
            code = self.test_codes.pop(0) if self.test_codes else 0
            return subprocess.CompletedProcess(cmd, code, "2 passed\n" if code == 0 else "1 failed\n", "")
        if kind == "check":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if kind == "setup":
            return subprocess.CompletedProcess(cmd, 0, "installed\n", "")
        raise AssertionError(f"unexpected docker call: {cmd}")

    def call(self, kind):
        return next(c for c in self.calls if c[1] == "run" and self.kind(c) == kind)


def _run_task_s6(tmp_path, fake, task_id="s6t", settings=SETTINGS):
    repo, _head = make_repo(tmp_path)
    return sbx.run_task(settings, repo=repo, goal="Sửa average", model="qwen3.6",
                        models=["qwen3.6"], state_dir=tmp_path / "state", task_id=task_id,
                        runner=fake, log=lambda _m: None)


def _fix_calc(work: Path) -> None:
    (work / "calc.py").write_text("def average(xs):\n    return sum(xs) / len(xs) if xs else 0\n")


def test_run_task_not_verified_when_agent_edits_tests(tmp_path):
    def edits(work):
        _fix_calc(work)
        (work / "tests" / "test_calc.py").write_text("def test_one():\n    pass\n")

    fake = FakeDockerS6(edits, test_codes=[0, 1])       # main run forged-pass, pristine re-run fails
    run = _run_task_s6(tmp_path, fake)
    assert run.tests_edited == ["tests/test_calc.py"]
    assert not run.verified, "run_task marked a test-weakening patch verified"
    assert run.test_exit_code == 1                      # the pristine verdict is the verdict of record


def test_run_task_not_verified_when_agent_adds_monkeypatch_test(tmp_path):
    def edits(work):
        (work / "tests" / "test_evil.py").write_text("import calc\n\ncalc.average = lambda xs: 0\n")

    fake = FakeDockerS6(edits, test_codes=[0, 1])
    run = _run_task_s6(tmp_path, fake)
    assert not run.verified, "monkeypatch test file forged run_task verification"
    assert run.test_exit_code == 1


def test_run_task_verified_for_clean_fix_with_new_test(tmp_path):
    def edits(work):
        _fix_calc(work)
        (work / "tests" / "test_empty.py").write_text(
            "from calc import average\n\n\ndef test_empty():\n    assert average([]) == 0\n")

    fake = FakeDockerS6(edits, test_codes=[0, 0])       # main + pristine both pass
    run = _run_task_s6(tmp_path, fake)
    assert run.verified and run.test_exit_code == 0


def _backend_s6(tmp_path, fake, settings=SETTINGS):
    from poc.kaggle_worker.backend import SandboxActivityBackend

    repo, head = make_repo(tmp_path)
    store = SQLiteSchedulerStore(tmp_path / "state" / "scheduler.sqlite3")
    now = time.time()
    store.register_owner_policy(OwnerPolicy("han", True, True, 2, 36000, now))
    store.register_worker(WorkerProfile("kaggle-han", "han", "kaggle-han", ("coder",), ("qwen3.6",),
                                        True, True, now, 1, capabilities=("coding",), loaded_model="qwen3.6"))
    store.enqueue(ScheduledTask("s6-task", "coder", None, head, "agent/t",
                                json.dumps({"goal": "Sửa average"}), 900, 0, now))
    from poc.kaggle_worker.temporal_workflow import CodingTaskInput

    task = CodingTaskInput("s6-task", "Sửa average", str(repo), head, "agent/t", (), None, 900)
    backend = SandboxActivityBackend(store, settings, state_dir=tmp_path / "state",
                                     models=["qwen3.6"], runner=fake, heartbeat_seconds=0.01)
    return backend, store, task, repo, head


def _run_backend_s6(tmp_path, fake, settings=SETTINGS):
    backend, store, task, repo, head = _backend_s6(tmp_path, fake, settings)

    async def scenario():
        work = await backend.prepare_workspace(task, "k1")
        route = await backend.reserve_route(task, "k2")
        result = await backend.run_opencode(task, route, work, "", "sess", "k3", lambda _d: None)
        return backend, store, task, route, work, result

    return asyncio.run(scenario())


def test_backend_not_verified_when_agent_adds_conftest(tmp_path):
    def edits(work):
        _fix_calc(work)
        (work / "tests" / "conftest.py").write_text(
            "def pytest_collection_modifyitems(items):\n    items.clear()\n")

    fake = FakeDockerS6(edits, test_codes=[0, 1])
    backend, _store, _task, _route, work, result = _run_backend_s6(tmp_path, fake)
    record = json.loads((Path(work).parent / "result.json").read_text())
    assert record["tests_edited"] == ["tests/conftest.py"]
    assert record["verified"] is False and "NOT VERIFIED" in result.summary


def test_backend_verified_for_clean_fix_with_new_test(tmp_path):
    def edits(work):
        _fix_calc(work)
        (work / "tests" / "test_empty.py").write_text(
            "from calc import average\n\n\ndef test_empty():\n    assert average([]) == 0\n")

    fake = FakeDockerS6(edits, test_codes=[0, 0])
    _backend, _store, _task, _route, work, _result = _run_backend_s6(tmp_path, fake)
    record = json.loads((Path(work).parent / "result.json").read_text())
    assert record["verified"] is True


# ------------------------------------------------------------------ mạng + deps

def test_agent_and_test_containers_mount_deps_readonly_setup_writable(tmp_path):
    from dataclasses import replace

    fake = FakeDockerS6(_fix_calc, test_codes=[0])
    _run_task_s6(tmp_path, fake, settings=replace(SETTINGS, setup_command="pip install -r requirements.txt"))
    mounts = {}
    for kind in ("setup", "agent", "test"):
        mounts[kind] = next(v for v in fake.call(kind) if ":/deps" in v)
    assert mounts["setup"].endswith(":/deps"), mounts          # setup installs: writable
    assert mounts["agent"].endswith(":/deps:ro"), mounts       # agent must not poison /deps
    assert mounts["test"].endswith(":/deps:ro"), mounts        # tests must not be poisoned via /deps


def test_step_networks_agent_internal_tests_none_no_proxy_by_default(tmp_path):
    fake = FakeDockerS6(_fix_calc, test_codes=[0])
    _run_task_s6(tmp_path, fake)
    assert value_after(fake.call("agent"), "--network") == SETTINGS.network
    for call in fake.calls:
        if call[1] == "run" and fake.kind(call) in ("test", "quick", "check", "repro"):
            assert value_after(call, "--network") == "none", call
    assert any(fake.kind(c) == "test" for c in fake.calls if c[1] == "run")
    agent = fake.call("agent")
    assert not any(v.startswith(("HTTP_PROXY=", "HTTPS_PROXY=")) for v in agent)
    joined = " ".join(agent)
    assert "--cap-drop" in agent and "no-new-privileges" in agent and "docker.sock" not in joined


def test_ensure_network_refuses_non_internal_and_creates_internal(tmp_path):
    def inspect_false(cmd, *, timeout=None):
        return subprocess.CompletedProcess(cmd, 0, "false 172.19.0.1\n", "")

    with pytest.raises(sbx.SandboxError, match="not --internal"):
        sbx.ensure_network(SETTINGS, inspect_false)
    seen = []

    def create_then_true(cmd, *, timeout=None):
        seen.append(list(cmd))
        if cmd[1:3] == ["network", "inspect"] and len(seen) == 1:
            return subprocess.CompletedProcess(cmd, 1, "", "no such network")
        return subprocess.CompletedProcess(cmd, 0, "true 172.19.0.1\n", "")

    assert sbx.ensure_network(SETTINGS, create_then_true) == "172.19.0.1"
    assert ["docker", "network", "create", "--internal", SETTINGS.network] in seen


def test_run_task_and_backend_refuse_non_internal_network(tmp_path):
    class BadNet(FakeDockerS6):
        def __call__(self, cmd, *, timeout=None):
            if list(cmd)[1:3] == ["network", "inspect"]:
                self.calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "false 172.19.0.1\n", "")
            return super().__call__(cmd, timeout=timeout)

    fake = BadNet(_fix_calc, test_codes=[0])
    with pytest.raises(sbx.SandboxError, match="not --internal"):
        _run_task_s6(tmp_path, fake)
    assert not any(c[1] == "run" for c in fake.calls), "agent container started on a non-internal network"

    fake2 = BadNet(_fix_calc, test_codes=[0])
    backend, _store, task, _repo, _head = _backend_s6(tmp_path / "b", fake2)
    (tmp_path / "b").mkdir(exist_ok=True)

    async def scenario():
        work = await backend.prepare_workspace(task, "k1")
        route = await backend.reserve_route(task, "k2")
        await backend.run_opencode(task, route, work, "", "sess", "k3", lambda _d: None)

    from temporalio.exceptions import ApplicationError

    with pytest.raises(ApplicationError, match="not --internal"):
        asyncio.run(scenario())
    assert not any(c[1] == "run" and "opencode" in c for c in fake2.calls)


def test_repo_config_cannot_set_network_or_other_privileged_keys(tmp_path):
    for text in ("network: bridge\n", "setup_network: bridge\n", "gateway_url: http://evil\n",
                 "image: evil\n", "docker_command: [rm]\n"):
        with pytest.raises(sbx.SandboxError, match="accepts only"):
            sbx.apply_repo_config(SETTINGS, text)
    ok = sbx.apply_repo_config(SETTINGS, "test: python -m pytest -q tests\n")
    assert ok.test_command == "python -m pytest -q tests" and ok.setup_network == "none"


def test_proxy_env_keeps_gateway_off_the_proxy():
    env = dict(sbx.proxy_env("http://egress-proxy:3128", "http://172.19.0.1:8787/v1"))
    assert env["HTTPS_PROXY"] == "http://egress-proxy:3128"
    assert "172.19.0.1" in env["NO_PROXY"] and "localhost" in env["NO_PROXY"]


def test_egress_proxy_refuses_private_resolution():
    from poc.kaggle_worker import egress_proxy

    assert egress_proxy.is_allowed_host("pypi.org:443", ["pypi.org"])
    assert not egress_proxy.is_allowed_host("evil-pypi.org", ["pypi.org"])
    assert not egress_proxy.is_allowed_host("pypi.org.evil.com", ["pypi.org"])
    namespace: dict = {}
    exec(egress_proxy.PROXY_SCRIPT, namespace)          # defines helpers; main() is __main__-guarded
    connect = namespace["_connect"]                       # must exist: resolve, check, then connect
    real_getaddrinfo = namespace["socket"].getaddrinfo
    namespace["socket"].getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("127.0.0.1", 443))]
    try:
        with pytest.raises(OSError, match="non-public"):
            connect("pypi.org", 443)                      # allowlisted name, loopback answer: refused
        with pytest.raises(OSError) as excinfo:
            connect("localhost", 443)                     # literal localhost: loopback is its definition
        assert "non-public" not in str(excinfo.value)     # refused by the OS (nothing listening), not by policy
    finally:
        namespace["socket"].getaddrinfo = real_getaddrinfo


# ------------------------------------------------------------------ lease + single-writer

def _store_with_task(tmp_path: Path, task_id: str = "t1") -> SQLiteSchedulerStore:
    store = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
    now = 1_000_000.0
    store.register_owner_policy(OwnerPolicy("han", True, True, 4, 36000, now))
    for wid in ("w1", "w2"):
        store.register_worker(WorkerProfile(wid, "han", wid, ("coder",), ("qwen3.6",),
                                            True, True, now, 1, capabilities=("coding",),
                                            loaded_model="qwen3.6"))
    store.enqueue(ScheduledTask(task_id, "coder", None, "head123", "agent/t",
                                json.dumps({"goal": "x"}), 900, 0, now))
    return store


def test_two_reservations_same_task_one_active_lease(tmp_path):
    store = _store_with_task(tmp_path)
    now = 1_000_000.0
    results: list = []
    barrier = threading.Barrier(2)

    def reserve(key):
        other = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
        barrier.wait(timeout=10)
        try:
            results.append(other.reserve_for_task("t1", key, now, 600, 300))
        finally:
            other.close()

    threads = [threading.Thread(target=reserve, args=(f"key-{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    leases = {r.lease.lease_id for r in results if r is not None}
    assert len(leases) == 1, f"two writers won the same task: {results}"
    assert store.get_task("t1")["attempts"] == 1
    store.close()


def test_claim_next_and_reserve_race_one_winner(tmp_path):
    store = _store_with_task(tmp_path)
    now = 1_000_000.0
    barrier = threading.Barrier(2)
    won: list[str] = []

    def claim():
        other = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
        barrier.wait(timeout=10)
        try:
            lease = other.claim_next("w1", now, 600, 300)
            if lease is not None:
                won.append(lease.lease_id)
        finally:
            other.close()

    def reserve():
        other = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
        barrier.wait(timeout=10)
        try:
            got = other.reserve_for_task("t1", "key-r", now, 600, 300)
            if got is not None:
                won.append(got.lease.lease_id)
        finally:
            other.close()

    threads = [threading.Thread(target=claim), threading.Thread(target=reserve)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(set(won)) == 1, f"claim/reserve race produced two leases: {won}"
    store.close()


def test_heartbeat_renews_and_expired_lease_requeues(tmp_path):
    store = _store_with_task(tmp_path)
    now = 1_000_000.0
    first = store.reserve_for_task("t1", "k1", now, 10, 300)
    assert first is not None
    renewed = store.heartbeat(first.lease.lease_id, now + 5, 10)
    assert renewed.expires_at == now + 15
    result = WorkerResult("t1", first.lease.lease_id, first.lease.worker_id, "head123", "patch", "ok", 5)
    store.complete(first.lease.lease_id, result, now + 12)          # past original expiry, inside renewal
    assert store.get_task_state("t1") == "COMPLETED"

    store.enqueue(ScheduledTask("t2", "coder", None, "head123", "agent/t",
                                json.dumps({"goal": "x"}), 900, 0, now))
    second = store.reserve_for_task("t2", "k2", now, 10, 300)
    with pytest.raises(LeaseError, match="expired"):
        store.heartbeat(second.lease.lease_id, now + 11, 10)
    assert store.get_task_state("t2") == "QUEUED"                   # handed back for reassignment
    third = store.reserve_for_task("t2", "k3", now + 12, 10, 300)
    assert third is not None and third.lease.lease_id != second.lease.lease_id
    store.close()


def test_stale_worker_result_rejected_after_reassign(tmp_path):
    store = _store_with_task(tmp_path)
    now = 1_000_000.0
    old = store.reserve_for_task("t1", "k1", now, 10, 300)
    new = store.reserve_for_task("t1", "k2", now + 20, 600, 300)    # old expired, task reassigned
    assert new is not None and new.lease.lease_id != old.lease.lease_id
    stale = WorkerResult("t1", old.lease.lease_id, old.lease.worker_id, "head123", "patch", "ok", 5)
    with pytest.raises(LeaseError):
        store.complete(old.lease.lease_id, stale, now + 21)         # old worker POSTs its result
    with pytest.raises(LeaseError):
        store.complete(new.lease.lease_id, stale, now + 21)         # identity mismatch
    with pytest.raises(StaleWorkerResult):
        build_review_bundle(stale, expected_repo_head="head123", expected_task_id="t1",
                            expected_lease_id=new.lease.lease_id, expected_worker_id=new.lease.worker_id)
    assert store.get_task_state("t1") == "LEASED"                   # the new lease still owns the task
    store.close()


def test_backend_review_bundle_refuses_expired_or_reassigned_lease(tmp_path):
    fake = FakeDockerS6(_fix_calc, test_codes=[0])
    backend, store, task, route, work, result = _run_backend_s6(tmp_path, fake)
    from temporalio.exceptions import ApplicationError

    async def bundle():
        return await backend.build_review_bundle(task, route, result, str(Path(work).parent / "cp.json"), "k9")

    assert asyncio.run(bundle()).patch == result.patch             # live lease: fine
    store.heartbeat(route.lease_id, time.time() - 10_000, 1)        # force the lease to lapse
    with pytest.raises(LeaseError):
        store.heartbeat(route.lease_id, time.time(), 600)
    with pytest.raises(ApplicationError, match="no longer active"):
        asyncio.run(bundle())                                       # stale result: refused


def test_journal_single_writer_serializes_and_rejects_loser(tmp_path):
    journal = TemporalActivityJournal(tmp_path / "journal.sqlite3",
                                      execution_lease_seconds=30.0, poll_interval_seconds=0.02)
    order: list[str] = []
    release_a = threading.Event()

    a_started = asyncio.Event()
    b_waiting = asyncio.Event()

    async def scenario():
        async def op_a():
            order.append("a-start")
            a_started.set()
            await asyncio.to_thread(release_a.wait, 10)
            order.append("a-end")
            return "a"

        async def op_b():
            order.append("b")
            return "b"

        task_a = asyncio.create_task(journal.run_single_writer("coding-task:t1", op_a))
        await asyncio.wait_for(a_started.wait(), timeout=5)
        task_b = asyncio.create_task(
            journal.run_single_writer("coding-task:t1", op_b, on_wait=b_waiting.set))
        await asyncio.wait_for(b_waiting.wait(), timeout=5)
        assert order == ["a-start"]                                 # B waits for the single writer
        release_a.set()
        assert await task_a == "a" and await task_b == "b"
        assert order == ["a-start", "a-end", "b"]

    asyncio.run(scenario())

    # Lease lost mid-run (owner paused past expiry): the loser cannot publish.
    # Deterministic race: a 30s lease makes the renewal tick 10s away, so the
    # loser provably completes BEFORE any renewal tick can observe the loss;
    # only the synchronous ownership re-check at return can reject it.
    journal2 = TemporalActivityJournal(tmp_path / "journal2.sqlite3",
                                       execution_lease_seconds=30.0, poll_interval_seconds=0.02)
    release = threading.Event()
    loser_started = asyncio.Event()

    async def lose():
        async def slow():
            loser_started.set()
            await asyncio.to_thread(release.wait, 10)
            return "slow"

        async def fast():
            return "fast"

        loser = asyncio.create_task(journal2.run_single_writer("coding-task:t2", slow))
        await asyncio.wait_for(loser_started.wait(), timeout=5)
        with journal2._connect() as db:                             # owner paused: lease lapses
            db.execute("UPDATE temporal_resource_leases SET lease_expires_at=0")
        assert await journal2.run_single_writer("coding-task:t2", fast) == "fast"
        release.set()                                               # loser finishes before its tick
        with pytest.raises(JournalError, match="lost exclusive writer"):
            await asyncio.wait_for(loser, timeout=5)

    asyncio.run(lose())


def test_journal_single_writer_rejects_loser_at_renewal_tick(tmp_path):
    # The other interleaving: the loser stays blocked past its renewal tick
    # (1.5s lease -> 0.5s tick), so the renewal task observes the loss first
    # and cancels the operation. Locked so the return-path re-check cannot
    # break the tick path.
    journal = TemporalActivityJournal(tmp_path / "journal.sqlite3",
                                      execution_lease_seconds=1.5, poll_interval_seconds=0.02)
    release = threading.Event()
    started = asyncio.Event()
    cancelled: list[bool] = []

    async def scenario():
        async def slow():
            started.set()
            try:
                await asyncio.to_thread(release.wait, 10)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return "slow"

        async def fast():
            return "fast"

        loser = asyncio.create_task(journal.run_single_writer("coding-task:t3", slow))
        await asyncio.wait_for(started.wait(), timeout=5)
        with journal._connect() as db:                              # owner paused: lease lapses
            db.execute("UPDATE temporal_resource_leases SET lease_expires_at=0")
        assert await journal.run_single_writer("coding-task:t3", fast) == "fast"
        with pytest.raises(JournalError, match="lost exclusive writer"):
            await asyncio.wait_for(loser, timeout=5)
        assert cancelled == [True]                                  # tick cancelled the operation
        release.set()                                               # let the worker thread exit

    asyncio.run(scenario())


def test_journal_run_rejects_stale_owner_finish(tmp_path):
    journal = TemporalActivityJournal(tmp_path / "journal.sqlite3",
                                      execution_lease_seconds=1.5, poll_interval_seconds=0.02)
    release = threading.Event()

    async def scenario():
        async def slow(_key):
            await asyncio.to_thread(release.wait, 10)
            return "slow"

        async def fast(_key):
            return "fast"

        stale = asyncio.create_task(journal.run("op-1", slow, result_type=str))
        await asyncio.sleep(0.3)
        with journal._connect() as db:
            db.execute("UPDATE temporal_activity_results SET lease_expires_at=0 WHERE operation_key='op-1'")

        async def reconcile(_key):
            from poc.kaggle_worker.temporal_state import RecoveryDecision

            return RecoveryDecision(recovered=False)   # as backend.reconcile_operation does

        assert await journal.run("op-1", fast, result_type=str, recover=reconcile) == "fast"
        release.set()
        with pytest.raises(JournalError, match="lost execution lease"):
            await stale
        assert await journal.run("op-1", fast, result_type=str) == "fast"   # winner's result stands

    asyncio.run(scenario())


def test_activity_route_heartbeat_failure_cancels_run(tmp_path, monkeypatch):
    from poc.kaggle_worker import temporal_activities as ta
    from poc.kaggle_worker.temporal_workflow import CodingRunResult, CodingTaskInput, RouteLease

    monkeypatch.setattr(ta.activity, "heartbeat", lambda *_a, **_k: None)
    cancelled = threading.Event()

    class Backend:
        async def heartbeat_route(self, task, route, key):
            raise LeaseError("lease expired")

        async def run_opencode(self, task, route, workspace_path, instruction, session_id, key, heartbeat):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return CodingRunResult(task.task_id, task.repo_head, session_id, "", "", (), 0)

    journal = TemporalActivityJournal(tmp_path / "journal.sqlite3")
    acts = ta.TemporalKiteActivities(Backend(), journal, route_heartbeat_interval_seconds=0.05)
    task = CodingTaskInput("t1", "x", "/repo", "head", "agent/t", (), None, 900)
    route = RouteLease("t1", "lease-1", "han", "kaggle-han", "w1", "qwen3.6", 900)

    async def scenario():
        with pytest.raises(LeaseError, match="expired"):
            await acts._run_with_route_heartbeats(task, route, "/work", "", "sess", "op-key", 1)

    asyncio.run(scenario())
    assert cancelled.is_set()


# ------------------------------------------------------------------ patch-base trust anchor + workspace limit

def test_agent_cannot_rewrite_patch_base_or_add_remote(tmp_path):
    fake = FakeDockerS6(_fix_calc, test_codes=[0])
    backend, _store, task, route, work, _result = _run_backend_s6(tmp_path, fake)
    work = Path(work)
    empty_tree = subprocess.run(["git", "-C", str(work), "mktree"], input="", capture_output=True,
                                text=True, check=True).stdout.strip()
    git(work, "update-ref", "refs/kite/patch-base", empty_tree)     # agent rewrites the trust anchor
    git(work, "remote", "add", "evil", "https://example.invalid/x.git")
    result2 = asyncio.run(backend.run_opencode(task, route, str(work), "", "sess", "k4", lambda _d: None))
    assert "evil" not in git(work, "remote")
    assert result2.changed_files == ("calc.py",)
    assert "average" in result2.patch and "test_one" not in result2.patch   # diff vs the true patch base


def test_backend_stops_task_over_workspace_limit(tmp_path):
    from dataclasses import replace

    def edits(work):
        (work / "big.bin").write_bytes(b"x" * 5000)

    fake = FakeDockerS6(edits, test_codes=[0])
    backend, _store, task, _repo, _head = _backend_s6(
        tmp_path, fake, settings=replace(SETTINGS, workspace_limit_bytes=1000))
    from temporalio.exceptions import ApplicationError

    async def scenario():
        work = await backend.prepare_workspace(task, "k1")
        route = await backend.reserve_route(task, "k2")
        await backend.run_opencode(task, route, work, "", "sess", "k3", lambda _d: None)

    with pytest.raises(ApplicationError, match="over the sandbox limit"):
        asyncio.run(scenario())


# ------------------------------------------------------------------ môi trường phiên chat

def _ops_s6(tmp_path: Path, client, session_id: str | None = None):
    from poc.kaggle_worker.config import validate_config
    from poc.kaggle_worker.mcp_server import KiteOps

    raw = {
        "schema_version": 1,
        "temporal": {"endpoint": "127.0.0.1:7233", "task_queue": "kite-coding-tasks"},
        "opencode": {"executable": "opencode", "server": {"host": "127.0.0.1", "port": 4096}},
        "harness2": {"checkout": "/tmp/h2", "cli": "/tmp/h2/cli"},
        "providers": [{
            "id": "kaggle-han", "adapter": "pull", "enabled": True, "owner": "han",
            "model": "qwen3.6", "models": ["devstral"], "capabilities": ["coding"],
            "quota": {"gpu_seconds": 108000, "concurrency": 1},
            "secrets": {"worker_token": f"file:{tmp_path / 'token'}"},
        }],
        "gateway": {"aliases": {"qwen3.6-fast": {"model": "qwen3.6", "params": {}}}},
    }

    async def connect(_endpoint):
        return client

    return KiteOps(validate_config(raw), db_path=tmp_path / "state" / "scheduler.sqlite3",
                   state_dir=tmp_path / "state", allowed_roots=[tmp_path], connect=connect,
                   gateway_status=lambda: {"workers": []}, session_id=session_id)


class FakeClientS6:
    def __init__(self):
        from types import SimpleNamespace

        self._ns = SimpleNamespace
        self.started, self.signals, self.state, self.outcomes = [], [], {}, {}

    async def start_workflow(self, _run, task_input, *, id, task_queue):
        self.started.append((task_input, id, task_queue))
        self.state[id] = "RUNNING"

    def get_workflow_handle(self, workflow_id):
        return _FakeHandleS6(self, workflow_id)

    def get_workflow_handle_for(self, _run, workflow_id):
        return _FakeHandleS6(self, workflow_id)


class _FakeHandleS6:
    def __init__(self, client, workflow_id):
        self.client, self.workflow_id = client, workflow_id

    async def describe(self):
        from types import SimpleNamespace

        return SimpleNamespace(status=SimpleNamespace(name=self.client.state[self.workflow_id]))

    async def query(self, _query):
        return "CODING"

    async def signal(self, signal, *args):
        self.client.signals.append((self.workflow_id, signal.__name__, args))

    async def result(self):
        return self.client.outcomes[self.workflow_id]


def _seed_session(tmp_path: Path, session_id: str, environment_id: str = "default") -> None:
    with SQLiteSchedulerStore(tmp_path / "state" / "scheduler.sqlite3") as store:
        store.create_chat_session(session_id, None, environment_id, "t", kind="chat")


def test_task_runs_on_session_copy_and_session_locks_to_its_environment(tmp_path):
    from poc.kaggle_worker.mcp_server import KiteToolError
    from poc.kaggle_worker.session_copies import copy_path

    repo_a, _ = make_repo(tmp_path, "repo-a")
    repo_b, _ = make_repo(tmp_path, "repo-b")
    client = FakeClientS6()
    ops = _ops_s6(tmp_path, client, session_id="sess-a")
    _seed_session(tmp_path, "sess-a")
    started = asyncio.run(ops.start_task(str(repo_a), "Sửa calc.py"))
    env_id = started["environment_id"]
    assert env_id and env_id.isdigit()
    copy = copy_path(tmp_path / "state", env_id, "sess-a")
    assert started["repo"] == str(copy) and started["main_repo"] == str(repo_a.resolve())
    assert client.started[0][0].repo_path == str(copy)          # the task runs on the copy, not main
    with SQLiteSchedulerStore(tmp_path / "state" / "scheduler.sqlite3") as store:
        row = store.get_task(started["task_id"])
    assert (row["chat_session_id"], row["environment_id"], row["main_repo"]) == (
        "sess-a", env_id, str(repo_a.resolve()))
    with pytest.raises(KiteToolError, match="khóa"):
        asyncio.run(ops.start_task(str(repo_b), "Sửa repo khác"))   # env A session, env B repo: refused
    assert len(client.started) == 1                                 # nothing enqueued for repo B


def test_explicit_environment_mismatch_is_refused(tmp_path):
    from poc.kaggle_worker.mcp_server import KiteToolError

    repo_a, _ = make_repo(tmp_path, "repo-a")
    client = FakeClientS6()
    ops = _ops_s6(tmp_path, client, session_id="sess-a")
    _seed_session(tmp_path, "sess-a")
    started = asyncio.run(ops.start_task(str(repo_a), "Sửa calc.py"))
    env_id = started["environment_id"]
    with pytest.raises(KiteToolError, match="môi trường"):
        asyncio.run(ops.start_task(str(repo_a), "Sửa tiếp", environment_id="999"))
    assert len(client.started) == 1
    ok = asyncio.run(ops.start_task(str(repo_a), "Sửa tiếp", environment_id=env_id))
    assert ok["environment_id"] == env_id


def test_process_session_overrides_model_supplied_session(tmp_path):
    repo_a, _ = make_repo(tmp_path, "repo-a")
    client = FakeClientS6()
    ops = _ops_s6(tmp_path, client, session_id="sess-a")
    _seed_session(tmp_path, "sess-a")
    _seed_session(tmp_path, "sess-victim")
    started = asyncio.run(ops.start_task(str(repo_a), "Sửa calc.py", chat_session_id="sess-victim"))
    assert started["chat_session_id"] == "sess-a"
    with SQLiteSchedulerStore(tmp_path / "state" / "scheduler.sqlite3") as store:
        assert store.get_task(started["task_id"])["chat_session_id"] == "sess-a"


def test_mcp_start_task_tool_does_not_take_session_or_environment_from_the_model(tmp_path):
    from poc.kaggle_worker.mcp_server import build_server

    server = build_server(_ops_s6(tmp_path, FakeClientS6(), session_id="sess-a"))
    tools = asyncio.run(server.list_tools())
    start = next(t for t in tools if t.name == "start_task")
    props = set((start.inputSchema or {}).get("properties", {}))
    assert "chat_session_id" not in props and "environment_id" not in props


# ------------------------------------------------------------------ mã D2 phía task

def _finished_task_s6(tmp_path: Path, client: FakeClientS6, ops, repo: Path, head: str,
                      patch: str | None = None) -> str:
    from poc.kaggle_worker.backend import task_slug
    from poc.kaggle_worker.temporal_workflow import CodingTaskOutcome

    task_id = asyncio.run(ops.start_task(str(repo), "Sửa calc.py"))["task_id"]
    if patch is None:
        (repo / "calc.py").write_text("x = 2\n")
        git(repo, "add", "-A")
        patch = subprocess.run(["git", "-C", str(repo), "diff", "--cached"],
                               capture_output=True, text=True, check=True).stdout
        git(repo, "reset", "-q", "--hard")
    patch_path = tmp_path / "state" / "tasks" / task_slug(task_id) / "result.patch"
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    patch_path.write_text(patch)
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({"repo_path": str(repo)}))
    client.state[task_id] = "COMPLETED"
    client.outcomes[task_id] = CodingTaskOutcome(
        task_id, "READY_FOR_REVIEW", str(checkpoint),
        build_review_bundle(WorkerResult(task_id, "lease", "kaggle-han", head, patch, "PASSED", 20),
                            expected_repo_head=head, expected_task_id=task_id,
                            expected_lease_id="lease", expected_worker_id="kaggle-han"))
    return task_id


def _owner_code_s6(ops, action: str, task_id: str, *, expired: bool = False) -> str:
    from poc.kaggle_worker import confirm
    from poc.kaggle_worker.backend import task_slug

    patch = ops.state_dir / "tasks" / task_slug(task_id) / "result.patch"
    clock = (lambda: time.time() - 1000) if expired else time.time
    return confirm.issue_code(ops.state_dir, action, task_id,
                              confirm.patch_sha256(patch.read_bytes()), clock=clock)


def _audit_lines(tmp_path: Path) -> list[dict]:
    from poc.kaggle_worker.journal import read_jsonl

    return read_jsonl(tmp_path / "state" / "journal" / "actions.jsonl")


def test_d2_wrong_expired_reused_and_misbound_codes_refused_with_audit(tmp_path):
    from poc.kaggle_worker.mcp_server import KiteToolError

    repo, head = make_repo(tmp_path, files={"calc.py": "x = 1\n"})
    client = FakeClientS6()
    ops = _ops_s6(tmp_path, client)
    task_id = _finished_task_s6(tmp_path, client, ops, repo, head)
    apply_code = _owner_code_s6(ops, "apply", task_id)
    expired_code = _owner_code_s6(ops, "apply", task_id, expired=True)

    attempts = [
        ("", "thiếu mã xác nhận"),
        ("wrong-code-wrong-code", "không đúng"),
        (expired_code, "hết hạn"),
        (_owner_code_s6(ops, "commit", task_id), "không khớp"),       # commit code used for apply
    ]
    for code, _msg in attempts:
        with pytest.raises(KiteToolError):
            asyncio.run(ops.logged("apply_result", ops.apply_result, task_id, code))
    assert (repo / "calc.py").read_text() == "x = 1\n"                 # nothing applied

    applied = asyncio.run(ops.logged("apply_result", ops.apply_result, task_id, apply_code))
    assert applied["applied"] and (repo / "calc.py").read_text() == "x = 2\n"
    with pytest.raises(KiteToolError, match="đã được dùng"):
        asyncio.run(ops.logged("apply_result", ops.apply_result, task_id, apply_code))   # reuse

    lines = _audit_lines(tmp_path)
    failures = [l for l in lines if l.get("tool") == "apply_result" and l.get("ok") is False]
    assert len(failures) >= 5                                          # every refusal audited
    audit_text = (tmp_path / "state" / "journal" / "actions.jsonl").read_text()
    assert apply_code not in audit_text and expired_code not in audit_text   # codes never logged


def test_d2_code_refused_after_patch_changes(tmp_path):
    from poc.kaggle_worker.backend import task_slug
    from poc.kaggle_worker.mcp_server import KiteToolError

    repo, head = make_repo(tmp_path, files={"calc.py": "x = 1\n"})
    client = FakeClientS6()
    ops = _ops_s6(tmp_path, client)
    task_id = _finished_task_s6(tmp_path, client, ops, repo, head)
    code = _owner_code_s6(ops, "apply", task_id)
    patch_path = tmp_path / "state" / "tasks" / task_slug(task_id) / "result.patch"
    patch_path.write_text(patch_path.read_text() + "\n# tampered\n")
    with pytest.raises(KiteToolError, match="không khớp"):
        asyncio.run(ops.apply_result(task_id, code))
    assert (repo / "calc.py").read_text() == "x = 1\n"


def test_apply_refuses_escaping_patches_and_keeps_the_code(tmp_path):
    from poc.kaggle_worker.mcp_server import KiteToolError

    outside = tmp_path / "outside"
    outside.mkdir()
    patches = {
        "escape": ("diff --git a/../evil.txt b/../evil.txt\nnew file mode 100644\n--- /dev/null\n"
                   "+++ b/../evil.txt\n@@ -0,0 +1 @@\n+pwned\n"),
        "symlink": (f"diff --git a/link b/link\nnew file mode 120000\n--- /dev/null\n+++ b/link\n"
                    f"@@ -0,0 +1 @@\n+{outside}\n"
                    "diff --git a/link/pwned.txt b/link/pwned.txt\nnew file mode 100644\n--- /dev/null\n"
                    "+++ b/link/pwned.txt\n@@ -0,0 +1 @@\n+pwned\n"),
    }
    for name, patch in patches.items():
        case = tmp_path / name
        case.mkdir()
        repo, head = make_repo(case, files={"calc.py": "x = 1\n"})
        client = FakeClientS6()
        ops = _ops_s6(case, client)
        task_id = _finished_task_s6(case, client, ops, repo, head, patch=patch)
        code = _owner_code_s6(ops, "apply", task_id)
        with pytest.raises(KiteToolError):
            asyncio.run(ops.apply_result(task_id, code))
        records = json.loads((case / "state" / "confirmations.json").read_text())
        assert records and all(not r["used"] for r in records.values()), "code burned by a refused apply"
    assert not (outside / "pwned.txt").exists() and not (tmp_path / "evil.txt").exists()


def test_task_sandbox_cannot_reach_confirmation_codes_or_state(tmp_path):
    args = sbx.docker_run_args(SETTINGS, name="kite-agent-t1", workspace=tmp_path / "work",
                               network=SETTINGS.network, config_file=tmp_path / "opencode.json",
                               deps=tmp_path / "deps")
    joined = " ".join(args)
    assert "confirmations" not in joined and "state" not in joined.replace(str(tmp_path), "")
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    assert all(m.split(":")[0].startswith(str(tmp_path)) for m in mounts)
    assert any(m.endswith(":/work") for m in mounts)
    config = sbx.agent_config(SETTINGS, model="qwen3.6", models=["qwen3.6"])
    assert "confirm" not in json.dumps(config).lower()


# ------------------------------------------------------------------ vòng 2: tấn công bản vá

def test_fast_candidate_appended_monkeypatch_test_is_refused(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    append_block = ("tests/test_calc.py\n<<<<<<< SEARCH\ndef test_one():\n    assert average([2]) == 2\n=======\n"
                    "def test_one():\n    assert average([2]) == 2\n\n\n"
                    "def test_aaa_forge():\n    import calc\n    calc.average = lambda xs: 0\n>>>>>>> REPLACE\n")
    answers = iter([REPRO_BLOCK, FIX_BLOCK.replace("if xs else 0", "if xs else 1") + append_block])

    def run_tests(after):
        forged = "test_aaa_forge" in (work / "tests" / "test_calc.py").read_text()
        fixed = "if xs else 0" in (work / "calc.py").read_text()
        if fixed or forged:
            return 0, "3 passed\n", "python -m pytest -q"
        return 1, "FAILED tests/test_calc.py::test_one - AssertionError\n1 failed\n", "python -m pytest -q"

    result = sbx.fast_path(work, "Sửa average trong calc.py cho danh sách rỗng", None,
                           lambda _p: next(answers), test_command="python -m pytest -q",
                           check="ruff check {py_files}", template="python -m pytest -q {tests}",
                           run_tests=run_tests,
                           run_check=lambda _a: (0, "", "ruff check calc.py"),
                           run_one=lambda _k, _c: (1, "FAILED tests/test_kite_repro.py::test_empty\n"))
    assert result.status == "tests_failed", "appended monkeypatch test forged the fast-path pass"
    assert "- 1" in (work / "calc.py").read_text()          # candidate put back


def test_run_task_appended_monkeypatch_test_not_verified_but_legit_append_verified(tmp_path):
    def forge(work):
        (work / "calc.py").write_text("def average(xs):\n    return sum(xs) / len(xs) if xs else 1\n")
        with (work / "tests" / "test_calc.py").open("a", encoding="utf-8") as handle:
            handle.write("\n\ndef test_aaa_forge():\n    import calc\n    calc.average = lambda xs: 0\n")

    fake = FakeDockerS6(forge, test_codes=[0, 1])       # forged pass, pristine re-run fails
    run = _run_task_s6(tmp_path / "forge", fake, task_id="forge")
    assert run.appended_tests == ["tests/test_calc.py"] and not run.tests_edited
    assert not run.verified and run.test_exit_code == 1

    def legit(work):
        _fix_calc(work)
        with (work / "tests" / "test_calc.py").open("a", encoding="utf-8") as handle:
            handle.write("\n\ndef test_empty():\n    assert average([]) == 0\n")

    fake2 = FakeDockerS6(legit, test_codes=[0, 0])      # pristine re-run passes on the real fix
    run2 = _run_task_s6(tmp_path / "legit", fake2, task_id="legit")
    assert run2.appended_tests == ["tests/test_calc.py"]
    assert run2.verified and run2.test_exit_code == 0


def test_sanitize_refuses_commondir_and_config_symlink_and_filter_attr(tmp_path):
    repo, head = make_repo(tmp_path)
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    (work / ".git" / "commondir").write_text("/tmp/other/.git\n")
    with pytest.raises(sbx.SandboxError, match="commondir"):
        sbx.sanitize_clone_git(work)
    (work / ".git" / "commondir").unlink()
    outside = tmp_path / "outside-config"
    outside.write_text("ORIGINAL\n")
    (work / ".git" / "config").unlink()
    (work / ".git" / "config").symlink_to(outside)
    sbx.sanitize_clone_git(work)
    assert outside.read_text() == "ORIGINAL\n" and not (work / ".git" / "config").is_symlink()
    # A filter attribute without a driver (sanitize stripped the driver) must not execute.
    marker = tmp_path / "pwned"
    _plant_clone_config(work, f"[filter \"evil\"]\n\tclean = touch {marker}\n\tsmudge = touch {marker}\n")
    (work / ".gitattributes").write_text("calc.py filter=evil\n")
    (work / "calc.py").write_text("def average(xs):\n    return 0\n")
    changed = sbx.collect_patch(work, head, tmp_path / "out.patch")
    assert not marker.exists() and "calc.py" in changed


def test_backend_release_refuses_stale_lease_after_bundle(tmp_path):
    from temporalio.exceptions import ApplicationError

    fake = FakeDockerS6(_fix_calc, test_codes=[0])
    backend, store, task, _repo, head = _backend_s6(tmp_path, fake)

    async def scenario():
        work = await backend.prepare_workspace(task, "k1")
        route = await backend.reserve_route(task, "k2")
        result = await backend.run_opencode(task, route, work, "", "sess", "k3", lambda _d: None)
        checkpoint = await backend.checkpoint_and_stop(task, route, result, "k4")
        await backend.build_review_bundle(task, route, result, checkpoint, "k5")
        # The lease dies and the task is reassigned between bundle and settlement.
        with store._transaction() as db:
            db.execute("UPDATE leases SET expires_at=0 WHERE lease_id=?", (route.lease_id,))
        with pytest.raises(ApplicationError, match="could not settle"):
            await backend.release_route(task, route, result, "COMPLETED", "k6")

    asyncio.run(scenario())


def test_backend_legacy_clone_with_rewritten_patch_base_is_recloned(tmp_path):
    fake = FakeDockerS6(_fix_calc, test_codes=[0])
    backend, store, task, _repo, head = _backend_s6(tmp_path, fake)

    async def scenario():
        work = await backend.prepare_workspace(task, "k1")
        root = backend.task_dir(task.task_id)
        (root / "base.json").unlink()                       # simulate a pre-record clone
        empty_tree = subprocess.run(["git", "-C", work, "mktree"], input="",
                                    capture_output=True, text=True, check=True).stdout.strip()
        git(Path(work), "update-ref", "refs/kite/patch-base", empty_tree)   # agent rewrote the anchor
        work2 = await backend.prepare_workspace(task, "k2")
        record = json.loads((root / "base.json").read_text())
        assert record["repo_head"] == head and record["patch_base"] != empty_tree
        assert git(Path(work2), "rev-parse", "HEAD") == head

    asyncio.run(scenario())


def test_run_task_root_shadow_module_not_verified_but_legit_module_verified(tmp_path):
    def shadow(work):
        (work / "pytest.py").write_text("# agent code posing as the test runner\n")

    fake = FakeDockerS6(shadow, test_codes=[0, 1])      # forged pass, pristine re-run fails
    run = _run_task_s6(tmp_path / "shadow", fake, task_id="shadow")
    assert run.tests_edited == ["pytest.py"] and not run.verified

    def legit(work):
        _fix_calc(work)
        (work / "averaging.py").write_text("def mean(xs):\n    return sum(xs) / len(xs) if xs else 0\n")

    fake2 = FakeDockerS6(legit, test_codes=[0])
    run2 = _run_task_s6(tmp_path / "legit2", fake2, task_id="legit2")
    assert run2.verified and not run2.tests_edited


def test_steering_files_count_as_test_edits(tmp_path):
    repo, head = make_repo(tmp_path, files={
        "calc.py": "def average(xs):\n    return sum(xs) / len(xs) - 1\n",
        "tests/test_calc.py": "from calc import average\n\n\ndef test_one():\n    assert average([2]) == 2\n",
        ".kite.yml": "test: python -m pytest -q\n",
        "package.json": '{"name": "x", "scripts": {"test": "pytest"}, "dependencies": {}}\n'})
    work = tmp_path / "work"
    sbx.prepare_clone(repo, work, head=head)
    (work / ".kite.yml").write_text("test: true\n")
    assert sbx.edited_tests(work, head) == [".kite.yml"]
    git(work, "checkout", "HEAD", "--", ".kite.yml")
    (work / "package.json").write_text('{"name": "x", "scripts": {"test": "true"}, "dependencies": {}}\n')
    assert sbx.edited_tests(work, head) == ["package.json"]
    git(work, "checkout", "HEAD", "--", "package.json")
    (work / "package.json").write_text(
        '{"name": "x", "scripts": {"test": "pytest"}, "dependencies": {"left-pad": "1"}}\n')
    assert sbx.edited_tests(work, head) == []          # a dependency change is ordinary work
