"""Sandbox tests with a fake Docker: hardening, clone isolation, setup step, patch, verification, config."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import subprocess

import pytest

from kite import sandbox as sbx
from kite.config import ConfigError, sandbox_settings_from_config, validate_config

SETTINGS = sbx.SandboxSettings(uid=1000)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "calc.py").write_text("def average(xs):\n    return sum(xs) / len(xs) - 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo


def value_after(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


class FakeDocker:
    """Stands in for `docker`: setup may create files, the agent edits the clone, tests return a code."""

    def __init__(self, *, test_returncode: int = 0, setup_returncode: int = 0,
                 agent_timeout: bool = False, test_returncodes: list[int] | None = None,
                 review: str = "none", quick_returncodes: list[int] | None = None,
                 check_returncodes: list[int] | None = None, repro_returncodes: list[int] | None = None,
                 quick_fail: str = "FAILED test_calc.py::test_empty - ZeroDivisionError\n1 failed\n",
                 repro_fail: str = "FAILED test_kite_repro.py::test_empty_list - ZeroDivisionError\n") -> None:
        self.calls: list[list[str]] = []
        self.test_returncode = test_returncode
        self.test_returncodes = list(test_returncodes or [])     # one per test run, then test_returncode
        self.setup_returncode = setup_returncode
        self.agent_timeout = agent_timeout
        self.review = review          # what the self-review pass does: none | improve | break
        self.quick_returncodes = list(quick_returncodes or [])
        self.check_returncodes = list(check_returncodes or [])
        self.repro_returncodes = list(repro_returncodes or [])
        self.quick_fail = quick_fail
        self.repro_fail = repro_fail

    def kind(self, cmd: list[str]) -> str:
        if cmd[1:2] == ["network"]:
            return "network"
        return value_after(cmd, "--name").split("-")[1]          # kite-<kind>-<task>

    def __call__(self, cmd, *, timeout=None):
        cmd = list(cmd)
        self.calls.append(cmd)
        if cmd[1:3] == ["network", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "true 172.19.0.1\n", "")
        if cmd[1:3] == ["network", "create"]:
            return subprocess.CompletedProcess(cmd, 0, "net-id\n", "")
        if cmd[:2] == ["docker", "kill"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        workspace = Path(value_after(cmd, "-v").rsplit(":/work", 1)[0])
        kind = self.kind(cmd)
        if kind == "setup":
            (workspace / "generated_by_setup.txt").write_text("artefact\n")
            return subprocess.CompletedProcess(cmd, self.setup_returncode, "installed\n", "")
        if kind == "agent" or kind.startswith("fix"):
            if self.agent_timeout:
                raise subprocess.TimeoutExpired(cmd, timeout, output="partial output")
            (workspace / "calc.py").write_text("def average(xs):\n    return sum(xs) / len(xs) if xs else 0\n")
            (workspace / "__pycache__").mkdir(exist_ok=True)
            (workspace / "__pycache__" / "calc.cpython-312.pyc").write_bytes(b"junk")
            return subprocess.CompletedProcess(cmd, 0, "\x1b[0m→ \x1b[0mEdit calc.py\nĐã sửa\n", "")
        if kind == "review":
            if self.review == "improve":
                (workspace / "calc.py").write_text("def average(xs):\n    return sum(xs) / len(xs) if xs else 0.0\n")
                (workspace / "test_edge.py").write_text("def test_new_edge():\n    pass\n")
            elif self.review == "break":
                (workspace / "calc.py").write_text("def average(xs):\n    return 1 / 0\n")
                (workspace / "scratch_review.py").write_text("print('tmp')\n")
            return subprocess.CompletedProcess(cmd, 0, "Đã rà soát\n", "")
        if kind == "quick":
            code = self.quick_returncodes.pop(0) if self.quick_returncodes else 0
            output = "1 passed\n" if code == 0 else self.quick_fail
            return subprocess.CompletedProcess(cmd, code, output, "")
        if kind == "repro":                     # the fast path's reproduction test, on the code before the fix
            code = self.repro_returncodes.pop(0) if self.repro_returncodes else 1
            output = "1 passed\n" if code == 0 else self.repro_fail
            return subprocess.CompletedProcess(cmd, code, output, "")
        if kind == "test":
            code = self.test_returncodes.pop(0) if self.test_returncodes else self.test_returncode
            output = "2 passed\n" if code == 0 else "FAILED test_calc.py::test_empty - ZeroDivisionError\n1 failed\n"
            return subprocess.CompletedProcess(cmd, code, output, "")
        if kind == "check":
            code = self.check_returncodes.pop(0) if self.check_returncodes else 0
            output = "" if code == 0 else "calc.py:2:12: F821 Undefined name `total`\nFound 1 error.\n"
            return subprocess.CompletedProcess(cmd, code, output, "")
        raise AssertionError(f"unexpected docker call: {cmd}")

    def call(self, kind: str) -> list[str]:
        return next(c for c in self.calls if c[:2] != ["docker", "kill"] and self.kind(c) == kind)

    def kinds(self) -> list[str]:
        """Container step kinds in order (the network ensure call is not a step)."""
        return [self.kind(c) for c in self.calls if self.kind(c) != "network"]


def run_task(tmp_path: Path, fake: FakeDocker, task_id: str, settings=SETTINGS, **kwargs):
    repo = make_repo(tmp_path)
    run = sbx.run_task(settings, repo=repo, goal="Sửa average", model="qwen3.6",
                       models=["qwen3.6", "qwen3.6-fast"], small_model="qwen3.6-fast",
                       state_dir=tmp_path / "state", task_id=task_id, runner=fake,
                       log=lambda _m: None, **kwargs)
    return repo, run


def test_agent_container_is_hardened_and_isolated(tmp_path):
    args = sbx.docker_run_args(SETTINGS, name="kite-agent-t1", workspace=tmp_path,
                               network="kite-sandbox-net", config_file=tmp_path / "opencode.json")
    joined = " ".join(args)
    assert value_after(args, "--network") == "kite-sandbox-net"
    assert value_after(args, "--cap-drop") == "ALL"
    assert "no-new-privileges" in args
    assert value_after(args, "--user") == "1000:1000"
    assert f"{tmp_path.resolve()}:/work" in args
    assert "--privileged" not in args and "/var/lib/kite" not in joined and "docker.sock" not in joined
    assert args[-1] == SETTINGS.image


def test_run_task_collects_patch_and_verifies_with_its_own_test_run(tmp_path):
    fake = FakeDocker()
    repo, run = run_task(tmp_path, fake, "t1")
    assert run.agent_status == "ok" and run.test_exit_code == 0 and run.verified
    assert run.setup_exit_code is None and run.patch_base == run.base_head
    assert run.changed_files == ["calc.py"]
    patch = Path(run.patch_path).read_text()
    assert "if xs else 0" in patch and "__pycache__" not in patch
    assert "- 1" in (repo / "calc.py").read_text()                     # original repo untouched
    assert sbx._git(Path(run.workspace), "remote") == ""               # nothing to push to
    assert "\x1b" not in run.agent_output_tail and "Edit calc.py" in run.agent_output_tail
    agent = fake.call("agent")
    assert value_after(agent, "-m") == "kite/qwen3.6"
    assert value_after(fake.call("test"), "--network") == "none"       # tests run fully offline
    config = json.loads((tmp_path / "state" / "t1" / "opencode.json").read_text())
    assert config["provider"]["kite"]["options"]["baseURL"] == "http://172.19.0.1:8787/v1"
    assert config["permission"]["bash"] == "allow" and config["small_model"] == "kite/qwen3.6-fast"
    assert json.loads((tmp_path / "state" / "t1" / "result.json").read_text())["verified"] is True


def test_the_aider_engine_edits_the_goal_files_with_the_kite_headers_and_leaves_no_trace(tmp_path):
    from dataclasses import replace

    class AiderDocker(FakeDocker):
        def __call__(self, cmd, *, timeout=None):
            result = super().__call__(cmd, timeout=timeout)
            if list(cmd)[1:2] != ["network"] and self.kind(list(cmd)) == "agent":
                workspace = Path(value_after(list(cmd), "-v").rsplit(":/work", 1)[0])
                (workspace / ".aider.tags.cache.v4").mkdir()
                (workspace / ".aider.tags.cache.v4" / "cache.db").write_bytes(b"x")
            return result

    fake = AiderDocker()
    token = tmp_path / "token"
    token.write_text("tok\n")
    settings = replace(SETTINGS, engine="aider", temperature=0.0, sandbox_token_file=str(token))
    run = sbx.run_task(settings, repo=make_repo(tmp_path), goal="Sửa average trong calc.py", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "state", task_id="ta", runner=fake,
                       log=lambda _m: None)
    agent = fake.call("agent")
    assert value_after(agent, "--model") == "openai/qwen3.6" and "OPENAI_API_BASE=http://172.19.0.1:8787/v1" in agent
    assert value_after(agent, "--message") == "Sửa average trong calc.py"      # the goal alone, as Aider's bench
    assert agent[-1] == "calc.py" and "--no-auto-commits" in agent              # the goal's file, never a test
    settings_file = tmp_path / "state" / "ta" / "aider-settings.yml"
    assert f"{settings_file.resolve()}:{sbx.AIDER_SETTINGS}:ro" in agent
    entry = json.loads(settings_file.read_text())[0]
    assert entry["extra_params"]["extra_headers"] == {"X-Kite-Task": "ta", "X-Kite-Task-Token": "tok"}
    assert entry["use_temperature"] == 0.0 and "edit_format" not in entry
    assert run.changed_files == ["calc.py"]                                     # .aider* is not part of the patch
    assert sbx.agent_command(SETTINGS, "m", "do it")[:4] == ["opencode", "run", "-m", "kite/m"]
    assert "use_temperature" not in json.loads(sbx.aider_settings(SETTINGS, model="m"))[0]   # Aider's own 0


def test_setup_runs_first_with_network_and_its_files_stay_out_of_the_patch(tmp_path):
    from dataclasses import replace

    fake = FakeDocker()
    _repo, run = run_task(tmp_path, fake, "t5", settings=replace(SETTINGS, setup_network="bridge"),
                          setup_command="pip install -r requirements.txt")
    kinds = [fake.kind(c) for c in fake.calls if fake.kind(c) != "network"]
    assert kinds == ["setup", "agent", "test", "review"]
    setup, agent, test = fake.call("setup"), fake.call("agent"), fake.call("test")
    assert value_after(setup, "--network") == "bridge"
    assert value_after(agent, "--network") == "kite-sandbox-net" and value_after(test, "--network") == "none"
    deps = str((tmp_path / "state" / "t5" / "deps").resolve()) + ":/deps"
    assert deps in setup and "PIP_USER=1" in setup and "PYTHONUSERBASE=/deps/python" in setup
    for call in (agent, test):          # only setup writes /deps; agent and tests get it read-only
        assert deps + ":ro" in call and "PIP_USER=1" in call and "PYTHONUSERBASE=/deps/python" in call
    assert setup[-3:] == ["sh", "-c", "pip install -r requirements.txt"]
    assert run.setup_exit_code == 0 and run.patch_base != run.base_head and run.verified
    assert run.changed_files == ["calc.py"]                           # setup artefact excluded
    assert "generated_by_setup" not in Path(run.patch_path).read_text()


def test_failed_setup_stops_before_the_agent_uses_any_gpu(tmp_path):
    fake = FakeDocker(setup_returncode=1)
    _repo, run = run_task(tmp_path, fake, "t6", setup_command="pip install nope")
    assert fake.kinds() == ["setup"]
    assert run.agent_status == "skipped" and not run.verified
    assert json.loads((tmp_path / "state" / "t6" / "result.json").read_text())["setup_exit_code"] == 1


def test_failing_tests_are_reported_and_not_verified(tmp_path):
    fake = FakeDocker(test_returncode=1)
    _repo, run = run_task(tmp_path, fake, "t2")
    assert run.test_exit_code == 1 and not run.verified
    assert "1 failed" in run.test_output_tail
    # Every fix round was used: agent, fix1, fix2, each followed by a test run.
    kinds = [fake.kind(c) for c in fake.calls if c[:2] != ["docker", "kill"]]
    assert [k for k in kinds if k != "network"] == ["agent", "test", "fix1", "test", "fix2", "test"] \
        and run.fix_rounds_used == 2


def test_failing_tests_go_back_to_the_agent_until_they_pass(tmp_path):
    fake = FakeDocker(test_returncodes=[1, 0])
    _repo, run = run_task(tmp_path, fake, "t9")
    assert run.verified and run.fix_rounds_used == 1 and run.test_exit_code == 0
    fix_prompt = fake.call("fix1")[-1]
    assert "THẤT BẠI" in fix_prompt and "ZeroDivisionError" in fix_prompt and "vòng sửa 1/2" in fix_prompt
    first_prompt = fake.call("agent")[-1]
    assert "Cách làm:" in first_prompt and "calc.py" in first_prompt     # guide + repo context
    log = (tmp_path / "state" / "t9" / "test.log").read_text()
    assert "after agent exit=1" in log and "after fix1 exit=0" in log


def test_no_fix_rounds_when_disabled_or_when_the_agent_failed(tmp_path):
    from dataclasses import replace
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    fake = FakeDocker(test_returncode=1)
    sbx.run_task(replace(SETTINGS, fix_rounds=0), repo=make_repo(tmp_path / "a"), goal="Sửa average",
                 model="qwen3.6", models=["qwen3.6"], state_dir=tmp_path / "state", task_id="t10",
                 runner=fake, log=lambda _m: None)
    assert fake.kinds() == ["agent", "test"]
    timeout = FakeDocker(agent_timeout=True, test_returncode=1)
    run = sbx.run_task(SETTINGS, repo=make_repo(tmp_path / "b"), goal="Sửa average", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "state", task_id="t11", runner=timeout,
                       log=lambda _m: None)
    assert run.fix_rounds_used == 0 and run.agent_status == "timeout"


def test_self_review_runs_only_after_tests_pass_and_unchanged_needs_no_retest(tmp_path):
    fake = FakeDocker()
    _repo, run = run_task(tmp_path, fake, "t13")
    assert fake.kinds() == ["agent", "test", "review"] and run.review == "unchanged"
    prompt = fake.call("review")[-1]
    assert "RÀ SOÁT" in prompt and "Sửa average" in prompt and "python -m pytest -q" in prompt
    assert value_after(fake.call("review"), "--network") == "kite-sandbox-net"
    failing = FakeDocker(test_returncode=1)
    (tmp_path / "x").mkdir()
    run_task(tmp_path / "x", failing, "t14")
    assert "review" not in [failing.kind(c) for c in failing.calls]           # tests never passed


def test_self_review_changes_are_kept_when_tests_still_pass(tmp_path):
    fake = FakeDocker(review="improve")
    _repo, run = run_task(tmp_path, fake, "t15")
    # The review added test_edge.py: it runs first (quick), then the full suite, then
    # the pristine verification re-run without the added test file.
    assert fake.kinds() == ["agent", "test", "review", "quick", "test", "test"]
    assert run.review == "kept" and run.verified and (run.quick_test_runs, run.full_test_runs) == (1, 3)
    assert sorted(run.changed_files) == ["calc.py", "test_edge.py"]
    assert "else 0.0" in Path(run.patch_path).read_text()


def test_self_review_that_breaks_tests_is_rolled_back(tmp_path):
    fake = FakeDocker(review="break", test_returncodes=[0, 1])
    _repo, run = run_task(tmp_path, fake, "t16")
    assert run.review == "reverted" and run.verified and run.test_exit_code == 0
    assert run.changed_files == ["calc.py"]
    patch = Path(run.patch_path).read_text()
    assert "if xs else 0" in patch and "1 / 0" not in patch and "scratch_review" not in patch
    assert "after review exit=1" in (tmp_path / "state" / "t16" / "test.log").read_text()


def test_self_review_off_for_non_coding_tasks_and_when_disabled(tmp_path):
    from dataclasses import replace
    for sub in ("a", "b"):
        (tmp_path / sub).mkdir()
    fake = FakeDocker(review="improve")
    sbx.run_task(SETTINGS, repo=make_repo(tmp_path / "a"), goal="Phân tích calc.py", model="qwen3.6",
                 models=["qwen3.6"], state_dir=tmp_path / "state", task_id="t17", task_type="analysis",
                 runner=fake, log=lambda _m: None)
    off = FakeDocker(review="improve")
    run = sbx.run_task(replace(SETTINGS, self_review=False), repo=make_repo(tmp_path / "b"), goal="Sửa average",
                       model="qwen3.6", models=["qwen3.6"], state_dir=tmp_path / "state", task_id="t18",
                       runner=off, log=lambda _m: None)
    assert "review" not in fake.kinds() + [off.kind(c) for c in off.calls]
    assert run.review == "skipped"


def test_run_without_context_for_the_baseline(tmp_path):
    (tmp_path / "a").mkdir()
    fake = FakeDocker()
    sbx.run_task(SETTINGS, repo=make_repo(tmp_path / "a"), goal="Sửa average trong calc.py", model="qwen3.6",
                 models=["qwen3.6"], state_dir=tmp_path / "state", task_id="t12", with_context=False,
                 runner=fake, log=lambda _m: None)
    assert "Ngữ cảnh repo" not in fake.call("agent")[-1]


def test_repo_context_lists_files_and_shows_the_ones_the_goal_names(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "README.md").write_text("# Calc\nTiny calculator.\n")
    (repo / "other.py").write_text("SECRET_LOOKING = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "more")
    context = sbx.repo_context(repo, "Sửa hàm average trong calc.py")
    assert "calc.py" in context and "return sum(xs)" in context and "Tiny calculator" in context
    assert "other.py" in context and "SECRET_LOOKING" not in context      # listed, not shown
    assert len(sbx.repo_context(repo, "x", max_chars=10)) < 400
    prompt = sbx.agent_prompt("Phân tích calc.py", "", task_type="analysis", context=context)
    assert "file:dòng" in prompt and "Kiểm tra lại bằng lệnh" not in prompt


def test_agent_timeout_kills_the_container(tmp_path):
    fake = FakeDocker(agent_timeout=True)
    _repo, run = run_task(tmp_path, fake, "t3")
    assert run.agent_status == "timeout" and not run.verified
    assert ["docker", "kill", "kite-agent-t3"] in fake.calls


def test_dirty_repository_and_bad_ids_are_rejected(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(sbx.SandboxError):
        sbx.run_task(SETTINGS, repo=repo, goal="x", model="qwen3.6", models=["qwen3.6"],
                     state_dir=tmp_path / "state", task_id="Bad_ID", runner=FakeDocker(), log=lambda _m: None)
    (repo / "calc.py").write_text("changed\n")
    with pytest.raises(sbx.SandboxError):
        sbx.run_task(SETTINGS, repo=repo, goal="x", model="qwen3.6", models=["qwen3.6"],
                     state_dir=tmp_path / "state", task_id="t4", runner=FakeDocker(), log=lambda _m: None)


def test_doctor_reports_every_isolation_check(tmp_path):
    def fake(cmd, *, timeout=None):
        cmd = list(cmd)
        if cmd[1:3] == ["version", "--format"]:
            return subprocess.CompletedProcess(cmd, 0, "29.0\n", "")
        if cmd[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        if cmd[1:3] == ["network", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "true\n", "")
        if cmd[-2:] == ["opencode", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "2.3.0\n", "")
        if "python" in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "gateway": 200, "internet": "URLError", "host_secrets_visible": False, "uid": 1000,
                "host_ssh_reachable": False, "host_https_reachable": False}) + "\n", "")
        raise AssertionError(cmd)

    checks = sbx.doctor(SETTINGS, runner=fake)
    assert set(checks) == {"docker", "image", "network_internal", "gateway_reachable",
                           "internet_blocked", "host_ports_blocked", "host_secrets_hidden",
                           "non_root", "opencode"}
    assert all(check["ok"] for check in checks.values())


def test_doctor_flags_a_host_port_the_sandbox_can_reach(tmp_path):
    def fake(cmd, *, timeout=None):
        cmd = list(cmd)
        if cmd[1:3] == ["version", "--format"]:
            return subprocess.CompletedProcess(cmd, 0, "29.0\n", "")
        if cmd[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        if cmd[1:3] == ["network", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "true\n", "")
        if cmd[-2:] == ["opencode", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "2.3.0\n", "")
        if "python" in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "gateway": 200, "internet": "URLError", "host_secrets_visible": False, "uid": 1000,
                "host_ssh_reachable": True, "host_https_reachable": False}) + "\n", "")
        raise AssertionError(cmd)

    checks = sbx.doctor(SETTINGS, runner=fake)
    assert checks["host_ports_blocked"]["ok"] is False
    assert "firewall" in checks["host_ports_blocked"]["detail"]


def test_doctor_sends_the_sandbox_client_token_like_a_task(tmp_path):
    token_file = tmp_path / "sandbox-token"
    token_file.write_text("tok-123\n")
    seen = {}

    def fake(cmd, *, timeout=None):
        cmd = list(cmd)
        if cmd[1:3] == ["version", "--format"]:
            return subprocess.CompletedProcess(cmd, 0, "29.0\n", "")
        if cmd[1:3] in (["image", "inspect"], ["network", "inspect"]):
            return subprocess.CompletedProcess(cmd, 0, "true\n", "")
        if cmd[-2:] == ["opencode", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "2.3.0\n", "")
        if "python" in cmd:
            work = Path(cmd[cmd.index("-v") + 1].split(":")[0])
            seen["token"] = (work / ".gateway-token").read_text()
            seen["argv"] = " ".join(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "gateway": 200, "internet": "URLError", "host_secrets_visible": False, "uid": 1000,
                "host_ssh_reachable": False, "host_https_reachable": False}) + "\n", "")
        raise AssertionError(cmd)

    checks = sbx.doctor(dataclasses.replace(SETTINGS, sandbox_token_file=str(token_file)), runner=fake)
    assert checks["gateway_reachable"]["ok"] is True
    assert seen["token"] == "tok-123" and "tok-123" not in seen["argv"]


def test_doctor_names_the_missing_token_when_the_gateway_refuses(monkeypatch):
    monkeypatch.delenv("KITE_SANDBOX_TOKEN_FILE", raising=False)

    def fake(cmd, *, timeout=None):
        cmd = list(cmd)
        if cmd[1:3] == ["version", "--format"]:
            return subprocess.CompletedProcess(cmd, 0, "29.0\n", "")
        if cmd[1:3] in (["image", "inspect"], ["network", "inspect"]):
            return subprocess.CompletedProcess(cmd, 0, "true\n", "")
        if cmd[-2:] == ["opencode", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "2.3.0\n", "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({
            "gateway": 401, "internet": "URLError", "host_secrets_visible": False, "uid": 1000,
            "host_ssh_reachable": False, "host_https_reachable": False}) + "\n", "")

    checks = sbx.doctor(dataclasses.replace(SETTINGS, sandbox_token_file=""), runner=fake)
    assert checks["gateway_reachable"]["ok"] is False
    assert "token" in checks["gateway_reachable"]["detail"]


def _config(**sandbox):
    return {
        "schema_version": 1,
        "temporal": {"endpoint": "127.0.0.1:7233", "task_queue": "q"},
        "opencode": {"executable": "opencode", "server": {"host": "127.0.0.1", "port": 4096}},
        "harness2": {"checkout": "/tmp/h2", "cli": "/tmp/h2/cli"},
        "providers": [],
        "sandbox": sandbox,
    }


def test_the_agent_sends_the_token_the_gateway_wrote_at_boot(tmp_path, monkeypatch):
    # Regression: the gateway wrote <state>/secrets/sandbox_client_token while the sandbox side
    # only looked at an unset setting/env var, so every agent request got a 401.
    from kite.gateway import issue_sandbox_client_token, sandbox_token_digest, sandbox_token_file

    monkeypatch.delenv("KITE_SANDBOX_TOKEN_FILE", raising=False)
    digest = issue_sandbox_client_token(sandbox_token_file(tmp_path))
    settings = sandbox_settings_from_config(validate_config(_config()), state_dir=tmp_path)
    config = sbx.agent_config(settings, model="qwen3.6", models=["qwen3.6"])
    token = config["provider"]["kite"]["options"]["headers"]["X-Kite-Task-Token"]
    assert sandbox_token_digest(token) == digest


def test_sandbox_config_validation_and_settings():
    settings = sandbox_settings_from_config(validate_config(_config(
        gateway_host="172.19.0.1", memory="1g", setup_command="pip install -r requirements.txt")))
    assert settings.gateway_url == "http://172.19.0.1:8787/v1" and settings.memory == "1g"
    assert settings.setup_command == "pip install -r requirements.txt" and settings.setup_network == "none"
    assert (settings.fast_retries, settings.fast_parallel) == (0, True)
    tuned = sandbox_settings_from_config(validate_config(_config(fast_retries=1, fast_parallel=False)))
    assert (tuned.fast_retries, tuned.fast_parallel) == (1, False)
    for bad in ({"gateway_host": "127.0.0.1"}, {"gateway_host": "8.8.8.8"}, {"network": "host"},
                {"memory": "lots"}, {"docker_command": []}, {"setup_network": "host"},
                {"setup_command": 3}, {"self_review": "yes"}, {"deps_cache": "on"}, {"quick_tests": 1},
                {"fast_retries": 4}, {"fast_retries": True}, {"fast_parallel": "yes"}):
        with pytest.raises(ConfigError):
            validate_config(_config(**bad))


def test_require_worker_fails_fast_without_a_live_worker():
    seen = []
    status = {"workers": [{"worker_id": "kaggle-han", "alive": False, "draining": False,
                           "models": ["qwen3.6", "devstral"]}]}

    def fetch(url):
        seen.append(url)
        return status

    with pytest.raises(sbx.SandboxError, match="no live worker"):
        sbx.require_worker(SETTINGS, "qwen3.6", fetch=fetch)
    assert seen[0] == "http://172.19.0.1:8787/status"
    status["workers"][0]["alive"] = True
    assert sbx.require_worker(SETTINGS, "qwen3.6", fetch=fetch)["worker_id"] == "kaggle-han"
    with pytest.raises(sbx.SandboxError):
        sbx.require_worker(SETTINGS, "gemma4", fetch=fetch)      # model nobody serves
    status["workers"][0]["draining"] = True
    with pytest.raises(sbx.SandboxError):
        sbx.require_worker(SETTINGS, "qwen3.6", fetch=fetch)     # worker is shutting down

    def unreachable(url):
        raise OSError("connection refused")

    with pytest.raises(sbx.SandboxError, match="cannot reach the gateway"):
        sbx.require_worker(SETTINGS, "qwen3.6", fetch=unreachable)


def test_a_repository_declares_its_own_setup_and_test_commands(tmp_path):
    from dataclasses import replace

    work = tmp_path / "w"
    work.mkdir()
    assert sbx.repo_settings(SETTINGS, work) is SETTINGS                 # no .kite.yml: operator defaults
    (work / ".kite.yml").write_text("setup: pip install -r svc/requirements.txt\n"
                                    "test: PYTHONPATH=. python -m pytest -q svc/tests\ntest_timeout: 900\n")
    mine = sbx.repo_settings(SETTINGS, work)
    assert (mine.setup_command, mine.test_command, mine.test_timeout_seconds) == (
        "pip install -r svc/requirements.txt", "PYTHONPATH=. python -m pytest -q svc/tests", 900)
    assert mine.setup_timeout_seconds == SETTINGS.setup_timeout_seconds
    assert sbx.repo_settings(replace(SETTINGS, repo_config=False), work).test_command == SETTINGS.test_command
    for bad in ("test: [1, 2]\n", "test_timeout: 5\n", "network: bridge\n", "test: 'unterminated\n", "- x\n"):
        (work / ".kite.yml").write_text(bad)
        with pytest.raises(sbx.SandboxError):
            sbx.repo_settings(SETTINGS, work)


def test_run_task_uses_the_repository_test_command(tmp_path):
    repo = make_repo(tmp_path)
    (repo / ".kite.yml").write_text("test: python -m pytest -q -k average\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "kite config")
    fake = FakeDocker()
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state", task_id="t20", runner=fake, log=lambda _m: None)
    assert fake.call("test")[-1] == "python -m pytest -q -k average"
    assert run.test_command == "python -m pytest -q -k average"
    assert "python -m pytest -q -k average" in fake.call("agent")[-1]   # the agent is told the same command


class DepsOnlyDocker(FakeDocker):
    """Setup installs into /deps only (like `pip install -r requirements.txt`), never into the clone."""

    def __call__(self, cmd, *, timeout=None):
        cmd = list(cmd)
        if cmd[:2] != ["docker", "kill"] and self.kind(cmd) == "setup":
            self.calls.append(cmd)
            mount = next(v for v in cmd if v.endswith(":/deps"))
            Path(mount.rsplit(":/deps", 1)[0], "python").mkdir(parents=True, exist_ok=True)
            Path(mount.rsplit(":/deps", 1)[0], "python", "lib.py").write_text("installed\n")
            return subprocess.CompletedProcess(cmd, 0, "installed\n", "")
        return super().__call__(cmd, timeout=timeout)


def test_deps_key_follows_the_dependency_files_only(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "svc").mkdir()
    (repo / "svc" / "requirements.txt").write_text("requests==2.0\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "deps")
    key = sbx.deps_key(SETTINGS, repo, "pip install -r svc/requirements.txt")
    assert key and sbx.deps_key(SETTINGS, repo, "") is None
    assert sbx.deps_key(SETTINGS, repo, "pip install -r svc/requirements.txt -q") != key     # other command
    (repo / "calc.py").write_text("x = 1\n")
    git(repo, "commit", "-qam", "code only")
    assert sbx.deps_key(SETTINGS, repo, "pip install -r svc/requirements.txt") == key
    (repo / "svc" / "requirements.txt").write_text("requests==2.1\n")
    git(repo, "commit", "-qam", "bump")
    assert sbx.deps_key(SETTINGS, repo, "pip install -r svc/requirements.txt") != key


def test_setup_is_installed_once_and_reused_read_only_by_later_tasks(tmp_path):
    cache = tmp_path / "deps-cache"
    repo = make_repo(tmp_path)
    first = DepsOnlyDocker()
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state", task_id="d1", runner=first, log=lambda _m: None,
                       setup_command="pip install -r requirements.txt", deps_cache=cache)
    assert run.verified and not run.setup_cached and "setup" in [first.kind(c) for c in first.calls]
    (stored,) = [p for p in cache.iterdir() if not p.name.startswith(".")]
    assert (stored / "python" / "lib.py").exists() and (tmp_path / "state" / "d1" / "deps").is_symlink()
    second = DepsOnlyDocker()
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state", task_id="d2", runner=second, log=lambda _m: None,
                       setup_command="pip install -r requirements.txt", deps_cache=cache)
    assert run.verified and run.setup_cached and run.setup_exit_code == 0
    assert "setup" not in [second.kind(c) for c in second.calls]
    mount = next(v for v in second.call("agent") if ":/deps" in v)
    assert mount == f"{stored.resolve()}:/deps:ro"                      # shared, so nobody may change it
    # A setup that also writes into the clone (node_modules, generated code) is never cached.
    writes = FakeDocker()
    (tmp_path / "w").mkdir()
    sbx.run_task(SETTINGS, repo=make_repo(tmp_path / "w"), goal="Sửa average", model="qwen3.6",
                 models=["qwen3.6"], state_dir=tmp_path / "state", task_id="d3", runner=writes,
                 log=lambda _m: None, setup_command="npm ci", deps_cache=cache)
    assert len([p for p in cache.iterdir() if not p.name.startswith(".")]) == 1
    assert not (tmp_path / "state" / "d3" / "deps").is_symlink()


def test_deps_are_copied_into_a_cache_on_another_disk(tmp_path, monkeypatch):
    import errno, os
    deps = tmp_path / "task" / "deps"
    (deps / "python").mkdir(parents=True)
    (deps / "python" / "lib.py").write_text("installed\n")
    real_rename = os.rename

    def rename(src, dst):
        if Path(src) == deps:                       # moving /deps out of the task dir crosses disks
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(src, dst)

    monkeypatch.setattr(sbx.os, "rename", rename)
    assert sbx.store_deps(tmp_path / "cache", "k1", deps)
    stored = tmp_path / "cache" / "k1"
    assert (stored / "python" / "lib.py").read_text() == "installed\n" and (stored / ".kite-ready").is_file()
    assert deps.is_symlink() and deps.resolve() == stored.resolve()
    assert [p.name for p in (tmp_path / "cache").iterdir()] == ["k1"]          # no staging left behind
    other = tmp_path / "task2" / "deps"
    (other / "python").mkdir(parents=True)
    assert not sbx.store_deps(tmp_path / "cache", "k1", other)                  # already stored
    assert other.is_dir() and not other.is_symlink()


def test_old_dependency_sets_are_pruned(tmp_path):
    import os
    for i in range(8):
        ready = tmp_path / f"k{i}" / ".kite-ready"
        ready.parent.mkdir()
        ready.write_text("x")
        os.utime(ready, (1000 + i, 1000 + i))       # long idle; k7 is the most recently used
    sbx.prune_deps(tmp_path, keep=6)
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"k{i}" for i in range(2, 8)]


def test_quick_test_template_comes_from_kite_yml_or_a_plain_pytest_command(tmp_path):
    from dataclasses import replace
    assert sbx.quick_template(SETTINGS) == "python -m pytest -q {tests}"
    assert sbx.quick_template(SETTINGS, 'PYTHONPATH=. python -m pytest -q -k "not slow"').endswith('"not slow" {tests}')
    for command in ("python -m pytest -q tests", "pytest && echo ok", "npm test", ""):
        assert sbx.quick_template(SETTINGS, command) == ""                  # cannot narrow these safely
    assert sbx.quick_template(replace(SETTINGS, quick_tests=False)) == ""
    repo = make_repo(tmp_path)
    (repo / ".kite.yml").write_text("test: python -m pytest -q svc/tests\nquick_test: python -m pytest -q {tests}\n")
    settings = sbx.repo_settings(SETTINGS, repo)
    assert sbx.quick_template(settings) == "python -m pytest -q {tests}"
    (repo / ".kite.yml").write_text("quick_test: python -m pytest -q\n")
    with pytest.raises(sbx.SandboxError, match="tests"):
        sbx.repo_settings(SETTINGS, repo)


def test_select_tests_takes_failing_written_and_related_tests(tmp_path):
    from kite import codemap
    from test_codemap import graph_data, make_repo as make_map_repo

    repo = make_map_repo(tmp_path)
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert sbx.select_tests(repo, base) == []
    (repo / "calc.py").write_text((repo / "calc.py").read_text().replace("- 1", "if xs else 0"))
    (repo / "test_new.py").write_text("def test_new():\n    pass\n")
    output = "FAILED test_calc.py::test_empty - AssertionError\nFAILED gone.py::test_x - E\n"
    assert sbx.select_tests(repo, base, last_output=output) == ["test_calc.py::test_empty", "test_new.py"]
    graph = codemap.CodeGraph(graph_data(), repo)
    assert sbx.select_tests(repo, base, graph) == ["test_new.py", "test_calc.py"]     # test_calc uses average()
    assert sbx.select_tests(repo, base, last_output=output, limit=1) == []         # too many: run everything
    assert sbx.quick_test_command("pytest -q {tests}", ["a b.py", "t.py::x"]) == "pytest -q 'a b.py' t.py::x"


def test_a_failing_quick_run_goes_straight_to_the_next_fix_round(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "test_calc.py").write_text("from calc import average\n\ndef test_empty():\n    assert average([]) == 0\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "tests")
    fake = FakeDocker(test_returncodes=[1], quick_returncodes=[1, 0])
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state", task_id="q1", runner=fake, log=lambda _m: None)
    assert fake.kinds() == ["agent", "test", "fix1", "quick", "fix2", "quick", "test", "review"]
    assert run.verified and (run.quick_test_runs, run.full_test_runs, run.fix_rounds_used) == (2, 2, 2)
    fix2 = [c for c in fake.calls if fake.kind(c) == "fix2"][0][-1]
    assert "`python -m pytest -q test_calc.py::test_empty` (không mạng)" in fix2       # what failed, and how
    assert "chạy riêng các file test liên quan" in fix2 and "<file test>" in fake.call("agent")[-1]
    log = (tmp_path / "state" / "q1" / "test.log").read_text()
    assert "quick after fix1 exit=1" in log and "quick after fix2 exit=0" in log and "after fix2 exit=0" in log


LOOP = "".join("> build · gemma4-26b\n→ Read schemas/admin.py\n> build · gemma4-26b\n← Write repro.py\n"
               "Wrote file successfully: repro.py\n> build · gemma4-26b\n$ python3 repro.py\n"
               f"Result: [name=None] in 0.{i}s\n" for i in range(6))


def test_stuck_watch_catches_a_repeating_block_but_not_progress():
    watch = sbx.StuckWatch()
    reason = ""
    for line in LOOP.splitlines():
        reason = watch.feed(line) or reason
    assert "lặp lại 4 lần cùng 3 bước" in reason and "→ Read schemas/admin.py" in reason
    assert len(watch.steps) == 12                                   # stopped at the fourth round, not later
    progress = "".join(f"> build · m\n← Edit calc.py\n> build · m\n$ pytest\n{i} failed\n" for i in range(6, 0, -1))
    assert sbx.StuckWatch().scan(progress) == ""                    # results change: still working
    assert sbx.StuckWatch().scan("> build · m\n$ ls\n" * 3) == ""     # three repeats are not enough
    assert sbx.StuckWatch().scan("> build · m\n$ ls\n" * 4).startswith("lặp lại 4 lần cùng 1 bước")


def test_a_stuck_agent_is_stopped_and_the_next_round_is_told_why(tmp_path):
    class Looping(FakeDocker):
        def __call__(self, cmd, *, timeout=None):
            if cmd[:2] != ["docker", "kill"] and self.kind(list(cmd)) == "agent":
                super().__call__(cmd, timeout=timeout)              # the edit happened, then it looped
                return subprocess.CompletedProcess(cmd, 0, LOOP, "")
            return super().__call__(cmd, timeout=timeout)

    fake = Looping(test_returncodes=[1, 0])
    _, run = run_task(tmp_path, fake, "stuck1")
    assert run.stuck_stops == 1 and run.fix_rounds_used == 1 and run.verified
    fix = fake.call("fix1")[-1]
    assert fix.startswith("Sửa average\nLần trước Kite đã dừng bạn vì lặp lại 4 lần")
    agent_log = (tmp_path / "state" / "stuck1" / "agent.log").read_text()
    assert "===== agent exit=125 =====" in agent_log and "[kite] stopped: lặp lại" in agent_log
    # Stuck but the fix was already in and tests pass: that still counts, and the review runs.
    fake = Looping(test_returncodes=[0])
    (tmp_path / "b").mkdir()
    _, run = run_task(tmp_path / "b", fake, "stuck2")
    assert run.agent_status == "stuck" and run.verified and "review" in fake.kinds()


def test_streaming_runner_stops_a_looping_process_right_away(tmp_path):
    import sys
    import time
    from dataclasses import replace

    marker = f"kite-stuck-{tmp_path.name}"
    script = tmp_path / f"{marker}.py"
    script.write_text(f"import sys, time\nsys.stdout.write({LOOP!r})\nsys.stdout.flush()\ntime.sleep(60)\n")
    settings = replace(SETTINGS, docker_command=("sh", "-c", f"pkill -f {marker}", "docker"))
    started = time.monotonic()
    code, output = sbx._run_step(settings, sbx.default_runner, name="kite-agent-x", timeout=50,
                                 args=[sys.executable, str(script)], watch=sbx.StuckWatch())
    assert code == 125 and "[kite] stopped: lặp lại 4 lần" in output and time.monotonic() - started < 20
    script.write_text("import time\nprint('> build · m', flush=True)\ntime.sleep(60)\n")
    code, output = sbx._run_step(settings, sbx.default_runner, name="kite-agent-x", timeout=2,
                                 args=[sys.executable, str(script)], watch=sbx.StuckWatch())
    assert code == 124 and "step timed out" in output


def checked_repo(tmp_path: Path, check: str = "ruff check --select F82 {py_files}") -> Path:
    repo = make_repo(tmp_path)
    (repo / ".kite.yml").write_text(f"test: python -m pytest -q\ncheck: {check}\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "kite.yml")
    return repo


def test_check_command_comes_from_kite_yml_and_fills_in_the_changed_files(tmp_path):
    repo = checked_repo(tmp_path)
    assert sbx.repo_settings(SETTINGS, repo).check_command == "ruff check --select F82 {py_files}"
    (repo / ".kite.yml").write_text("check: ruff check {tests}\n")
    with pytest.raises(sbx.SandboxError, match="py_files"):
        sbx.repo_settings(SETTINGS, repo)
    files = ["calc.py", "docs/a b.md", "pkg/types.pyi"]
    assert sbx.check_command("ruff check {py_files}", files) == "ruff check calc.py pkg/types.pyi"
    assert sbx.check_command("prettier --check {files}", files) == "prettier --check calc.py 'docs/a b.md' pkg/types.pyi"
    assert sbx.check_command("ruff check {py_files}", ["README.md"]) == ""          # nothing to check: skipped
    assert sbx.check_command("mypy .", []) == "mypy ." and sbx.check_command("", files) == ""
    assert "ruff check" in sbx.suggest_repo_config(["calc.py"], "[tool.ruff]\nline-length = 100\n")


def test_changed_scratch_and_broken_files_are_found(tmp_path):
    repo = make_repo(tmp_path)
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "calc.py").write_text("def average(xs):\n    return sum(xs) / len(xs) if xs else 0\n")
    (repo / "tools").mkdir()
    (repo / "tools" / "report.py").write_text("def report(:\n    pass\n")
    (repo / "reproduce_bug.py").write_text("print(1)\n")
    (repo / "calc.py.orig").write_text("old\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_debug_mode.py").write_text("def test_x():\n    pass\n")
    files = sbx.changed_files(repo, base)
    assert set(files) == {"calc.py", "tools/report.py", "reproduce_bug.py", "calc.py.orig", "tests/test_debug_mode.py"}
    assert sbx.scratch_files(repo, base) == ["calc.py.orig", "reproduce_bug.py"]     # a real test is not scratch
    problems = sbx.syntax_errors(repo, files)
    assert problems.startswith("tools/report.py:1: SyntaxError") and "calc.py:" not in problems
    assert sbx.syntax_command(problems) == "python -m py_compile tools/report.py"


def test_a_failing_check_goes_back_to_the_agent_like_a_failing_test(tmp_path):
    repo = checked_repo(tmp_path)
    fake = FakeDocker(check_returncodes=[1, 0])
    logs: list[str] = []
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state", task_id="c1", runner=fake, log=logs.append)
    assert fake.kinds() == ["agent", "test", "check", "fix1", "test", "check", "review"]
    assert run.verified and run.check_exit_code == 0 and run.check_runs == 2 and run.fix_rounds_used == 1
    assert fake.call("check")[-1] == "ruff check --select F82 calc.py"            # only the changed file
    assert value_after(fake.call("check"), "--network") == "none"
    fix = fake.call("fix1")[-1]
    assert "Test đã QUA, nhưng Kite chạy kiểm tra `ruff check --select F82 calc.py`" in fix
    assert "F821 Undefined name `total`" in fix and "không thêm `# noqa`" in fix
    assert "Kite còn kiểm tra bằng `ruff check --select F82 <file .py đã sửa>`" in fake.call("agent")[-1]
    review = fake.call("review")[-1]
    assert "và `ruff check --select F82 <file .py đã sửa>`" in review and "Danh sách rà soát:" in review
    assert "Bảo mật: không ghi cứng mật khẩu" in review
    assert any("test qua nhưng kiểm tra lỗi (exit 1)" in line for line in logs)
    # Never fixed within the rounds: not verified, and no review on top of a failing check.
    fake = FakeDocker(check_returncodes=[1, 1, 1])
    (tmp_path / "b").mkdir()
    run = sbx.run_task(SETTINGS, repo=checked_repo(tmp_path / "b"), goal="Sửa average", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "state", task_id="c2", runner=fake,
                       log=lambda _m: None)
    assert not run.verified and run.check_exit_code == 1 and run.fix_rounds_used == 2
    assert "review" not in fake.kinds()
    assert "F821" in run.check_output_tail and run.to_dict()["verified"] is False


def test_a_review_that_breaks_the_check_is_rolled_back(tmp_path):
    fake = FakeDocker(review="improve", check_returncodes=[0, 1])
    logs: list[str] = []
    run = sbx.run_task(SETTINGS, repo=checked_repo(tmp_path), goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state", task_id="c4", runner=fake, log=logs.append)
    assert fake.kinds()[-4:] == ["review", "quick", "test", "check"]   # it added a test
    assert run.review == "reverted" and run.verified and run.check_exit_code == 0
    assert "else 0.0" not in (tmp_path / "state" / "c4" / "result.patch").read_text()
    assert any("kiểm tra 1): trả lại bản trước" in line for line in logs)


def test_a_check_tool_that_is_not_installed_is_not_the_agents_job(tmp_path):
    fake = FakeDocker(check_returncodes=[127])
    logs: list[str] = []
    run = sbx.run_task(SETTINGS, repo=checked_repo(tmp_path), goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state", task_id="c3", runner=fake, log=logs.append)
    assert fake.kinds() == ["agent", "test", "check"]
    assert not run.verified and run.check_exit_code == 127 and run.fix_rounds_used == 0
    assert any("setup đã cài công cụ đó chưa" in line for line in logs)


def test_a_syntax_error_outside_the_tests_is_caught_without_a_check(tmp_path):
    class Broken(FakeDocker):
        def __call__(self, cmd, *, timeout=None):
            result = super().__call__(cmd, timeout=timeout)
            if cmd[:2] != ["docker", "kill"] and self.kind(list(cmd)) == "agent":
                workspace = Path(value_after(list(cmd), "-v").rsplit(":/work", 1)[0])
                (workspace / "cli.py").write_text("def main(:\n    pass\n")      # not imported by any test
            return result

    fake = Broken()
    _, run = run_task(tmp_path, fake, "s1")
    assert fake.kinds()[:3] == ["agent", "test", "fix1"]
    assert "`python -m py_compile cli.py`" in fake.call("fix1")[-1] and "SyntaxError" in fake.call("fix1")[-1]
    assert run.check_exit_code == 1 and not run.verified          # the fake fix rounds never repair cli.py
    assert (tmp_path / "state" / "s1" / "test.log").read_text().count("===== syntax after") == 3


def test_scratch_files_are_flagged_for_the_review_and_in_the_result(tmp_path):
    class Messy(FakeDocker):
        def __call__(self, cmd, *, timeout=None):
            result = super().__call__(cmd, timeout=timeout)
            if cmd[:2] != ["docker", "kill"] and self.kind(list(cmd)) == "agent":
                workspace = Path(value_after(list(cmd), "-v").rsplit(":/work", 1)[0])
                (workspace / "repro_average.py").write_text("print(1)\n")
            return result

    fake = Messy()
    logs: list[str] = []
    repo = make_repo(tmp_path)
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state", task_id="m1", runner=fake, log=logs.append)
    assert run.verified and run.scratch_files == ["repro_average.py"]
    assert "File mới trông như file thử: repro_average.py" in fake.call("review")[-1]
    assert any("có file trông như file thử: repro_average.py" in line for line in logs)


FIX = """Sửa như sau.

calc.py
<<<<<<< SEARCH
    return sum(xs) / len(xs) - 1
=======
    return sum(xs) / len(xs) if xs else 0
>>>>>>> REPLACE
"""


def test_edit_blocks_apply_all_or_nothing_and_stay_inside_the_repo(tmp_path):
    from kite import editblocks as eb

    (tmp_path / "a.py").write_text("x = 1\nmax = 10\n\nclass A:\n    def f(self):\n        return 1\n")
    blocks = eb.parse("```python\na.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n```\n"
                      "<<<<<<< SEARCH\ndef f(self):\n    return 1\n=======\ndef f(self):\n    return 2\n"
                      ">>>>>>> REPLACE\n\nnew/t.py\n<<<<<<< SEARCH\n=======\nok = True\n>>>>>>> REPLACE\n")
    assert [b.path for b in blocks] == ["a.py", "a.py", "new/t.py"]          # second block reuses the file
    assert eb.apply(tmp_path, blocks) == ["a.py", "new/t.py"]
    assert (tmp_path / "a.py").read_text() == "x = 2\nmax = 10\n\nclass A:\n    def f(self):\n        return 2\n"
    for bad, why in (("a.py\n<<<<<<< SEARCH\nnope\n=======\ny\n>>>>>>> REPLACE", "not in the file"),
                     ("../x.py\n<<<<<<< SEARCH\n=======\ny\n>>>>>>> REPLACE", "inside the repository"),
                     ("a.py\n<<<<<<< SEARCH\n=======\ny\n>>>>>>> REPLACE", "file exists"),
                     ("a.py\n<<<<<<< SEARCH\nx = 2\n=======\nx = 3\n>>>>>>> REPLACE\n"
                      "a.py\n<<<<<<< SEARCH\nmissing\n=======\nz\n>>>>>>> REPLACE", "not in the file")):
        with pytest.raises(eb.EditError, match=why):
            eb.apply(tmp_path, eb.parse(bad))
    assert "x = 2" in (tmp_path / "a.py").read_text()                       # nothing half-applied
    (tmp_path / "d.py").write_text("a = 1\nb = 2\na = 1\n")
    with pytest.raises(eb.EditError, match="more than one place"):
        eb.apply(tmp_path, eb.parse("d.py\n<<<<<<< SEARCH\na = 1\n=======\na = 0\n>>>>>>> REPLACE"))



def test_workspace_over_the_limit_aborts_the_task(tmp_path):
    from dataclasses import replace

    (tmp_path / "big.bin").write_bytes(b"x" * 2048)
    with pytest.raises(sbx.SandboxError, match="over the sandbox limit"):
        sbx.check_workspace_limit(replace(SETTINGS, workspace_limit_bytes=1024), tmp_path)
    sbx.check_workspace_limit(replace(SETTINGS, workspace_limit_bytes=4096), tmp_path)   # under: fine
    sbx.check_workspace_limit(replace(SETTINGS, workspace_limit_bytes=0), tmp_path)      # 0 = no limit
    # End to end: the agent step writes into the workspace, then the guard stops the task.
    fake = FakeDocker()
    (tmp_path / "r").mkdir()
    with pytest.raises(sbx.SandboxError, match="over the sandbox limit"):
        sbx.run_task(replace(SETTINGS, workspace_limit_bytes=10), repo=make_repo(tmp_path / "r"),
                     goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                     state_dir=tmp_path / "state", task_id="big1", runner=fake, log=lambda _m: None)
    # And every container gets no swap beyond its memory limit.
    args = sbx.docker_run_args(SETTINGS, name="kite-agent-t1", workspace=tmp_path, network="none")
    assert value_after(args, "--memory-swap") == value_after(args, "--memory") == SETTINGS.memory


def test_setup_network_defaults_to_none_and_an_opt_in_warns_once_per_repo(tmp_path):
    from dataclasses import replace

    assert sbx.SandboxSettings().setup_network == "none"
    repo = make_repo(tmp_path)
    lines: list[str] = []
    opted_in = replace(SETTINGS, setup_network="bridge")
    for task_id in ("net1", "net2"):
        fake = FakeDocker()
        sbx.run_task(opted_in, repo=repo, goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                     state_dir=tmp_path / "state", task_id=task_id, runner=fake,
                     log=lines.append, setup_command="pip install x")
        assert value_after(fake.call("setup"), "--network") == "bridge"
    warnings = [line for line in lines if "CẢNH BÁO" in line]
    assert len(warnings) == 1 and "setup_network=bridge" in warnings[0]     # first time only
    # The default: setup runs with no network at all, and no warning is emitted.
    quiet: list[str] = []
    fake = FakeDocker()
    sbx.run_task(SETTINGS, repo=repo, goal="Sửa average", model="qwen3.6", models=["qwen3.6"],
                 state_dir=tmp_path / "state2", task_id="net3", runner=fake,
                 log=quiet.append, setup_command="pip install x")
    assert value_after(fake.call("setup"), "--network") == "none"
    assert not any("CẢNH BÁO" in line for line in quiet)


def test_agent_config_carries_the_sandbox_token_when_the_token_file_exists(tmp_path):
    token_file = tmp_path / "sandbox_client_token"
    token_file.write_text("tok-abc-123\n", encoding="utf-8")
    settings = sbx.SandboxSettings(sandbox_token_file=str(token_file))
    config = sbx.agent_config(settings, model="m", models=["m"], task_tag="sbx-1")
    headers = config["provider"]["kite"]["options"]["headers"]
    assert headers["X-Kite-Task-Token"] == "tok-abc-123" and headers["X-Kite-Task"] == "sbx-1"
    # Missing file (older gateway): no header, no crash.
    missing = sbx.SandboxSettings(sandbox_token_file=str(tmp_path / "nope"))
    config = sbx.agent_config(missing, model="m", models=["m"], task_tag="sbx-1")
    assert "X-Kite-Task-Token" not in config["provider"]["kite"]["options"]["headers"]
    # Nothing configured at all: no header either.
    config = sbx.agent_config(sbx.SandboxSettings(), model="m", models=["m"], task_tag="sbx-1")
    assert "options" not in config["provider"]["kite"]["models"]["m"]
    set_ = sbx.agent_config(sbx.SandboxSettings(temperature=0.0), model="m", models=["m", "n"])
    assert [e["options"] for e in set_["provider"]["kite"]["models"].values()] == [{"temperature": 0.0}] * 2
    assert "X-Kite-Task-Token" not in config["provider"]["kite"]["options"]["headers"]


def test_edit_blocks_reject_a_symlink_that_escapes_the_workspace(tmp_path):
    from kite import editblocks as eb

    workspace = tmp_path / "work"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("token = 'old'\n")
    (workspace / "docs").symlink_to(outside, target_is_directory=True)
    (workspace / "link.py").symlink_to(outside / "secret.py")
    # Through a linked directory and through a linked file: both resolve outside.
    for path in ("docs/secret.py", "docs/new.py", "link.py"):
        with pytest.raises(eb.EditError, match="symlink escape"):
            eb._safe_path(workspace, path)
    with pytest.raises(eb.EditError, match="symlink escape"):
        eb.apply(workspace, eb.parse("docs/new.py\n<<<<<<< SEARCH\n=======\nx = 1\n>>>>>>> REPLACE"))
    assert not (outside / "new.py").exists() and (outside / "secret.py").read_text() == "token = 'old'\n"
    # A symlink that stays inside the workspace is fine, and so is a plain path.
    (workspace / "real.py").write_text("x = 1\n")
    (workspace / "alias.py").symlink_to(workspace / "real.py")
    assert eb._safe_path(workspace, "alias.py") == (workspace / "real.py").resolve()
    assert eb.apply(workspace, eb.parse(
        "real.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE")) == ["real.py"]


def test_a_block_that_names_the_wrong_file_goes_to_the_one_file_with_its_search_text(tmp_path):
    from kite import editblocks as eb

    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "main.py").write_text("def meter(r):\n    if r in (401, 403):\n        return False\n")
    (tmp_path / "svc" / "tables.py").write_text("PAGES = 1\n\n\ndef query():\n    return []\n")
    (tmp_path / "svc" / "copy.py").write_text("def query():\n    return []\n")
    # Bench v5: the prompt's made-up example path above the blocks (3 of 4 tasks), SEARCH text right.
    answer = ("đường/dẫn/tới/file.py\n<<<<<<< SEARCH\n    if r in (401, 403):\n=======\n"
              "    if r in (401, 403, 404):\n>>>>>>> REPLACE\n\n"
              "svc/main.py\n<<<<<<< SEARCH\nPAGES = 1\n=======\nPAGES = 100\n>>>>>>> REPLACE\n")
    with pytest.raises(eb.EditError, match="does not exist"):
        eb.apply(tmp_path, eb.parse(answer))                     # nowhere to look: as before
    every = ["svc/copy.py", "svc/main.py", "svc/tables.py"]
    notes: list[str] = []
    assert eb.apply(tmp_path, eb.parse(answer), [["svc/main.py"], every], notes) == ["svc/main.py", "svc/tables.py"]
    assert notes == ["đường/dẫn/tới/file.py → svc/main.py", "svc/main.py → svc/tables.py"]
    assert "(401, 403, 404)" in (tmp_path / "svc" / "main.py").read_text()
    assert (tmp_path / "svc" / "tables.py").read_text().startswith("PAGES = 100\n")
    # The same text in two files: no guess, unless the files the model was shown settle it.
    twice = "x.py\n<<<<<<< SEARCH\ndef query():\n    return []\n=======\ndef query():\n    return [1]\n>>>>>>> REPLACE"
    with pytest.raises(eb.EditError, match="several files"):
        eb.apply(tmp_path, eb.parse(twice), [["svc/main.py"], every])
    assert eb.apply(tmp_path, eb.parse(twice), [["svc/copy.py"], every]) == ["svc/copy.py"]
    assert (tmp_path / "svc" / "tables.py").read_text().endswith("return []\n")



def test_a_long_search_with_a_slip_on_a_line_the_block_keeps_still_applies(tmp_path):
    from kite import editblocks as eb

    # Bench v5, R3: a 13-line SEARCH that added a method copied `{LIMIT} — reduce` as `{LIMIT — reduce`,
    # the same way in SEARCH and REPLACE: everything else was right.
    body = ["class Models:", "    LIMIT = 400", "", "    def put(self, blob):", "        if len(blob) > self.LIMIT:",
            "            raise ValueError(", '                f"blob {len(blob)} bytes "',
            '                f"{self.LIMIT} — reduce n_estimators"', "            )", "        self.save(blob)"]
    (tmp_path / "t.py").write_text("\n".join(["import os", "", *body, ""]))
    slipped = [line.replace("{self.LIMIT} —", "{self.LIMIT —") for line in body]
    added = ["    def get_metadata(self):", "        return self.read()", ""]
    block = lambda search, replace: ("t.py\n<<<<<<< SEARCH\n" + "\n".join(search) + "\n=======\n"
                                     + "\n".join(replace) + "\n>>>>>>> REPLACE\n")
    notes: list[str] = []
    eb.apply(tmp_path, eb.parse(block(slipped, slipped[:3] + added + slipped[3:])), notes=notes)
    text = (tmp_path / "t.py").read_text()
    assert "def get_metadata(self):" in text and 'f"{self.LIMIT} — reduce n_estimators"' in text
    assert notes == ["t.py: line 10 kept as in the file (SEARCH had it slightly different)"]
    (tmp_path / "t.py").write_text("\n".join(["import os", "", *body, ""]))
    for search, replace in ((slipped, [l.replace("reduce", "lower") for l in slipped]),   # changes the slipped line
                            (slipped[5:], slipped[5:] + ["        return True"])):            # too short to guess
        with pytest.raises(eb.EditError, match="not in the file"):
            eb.apply(tmp_path, eb.parse(block(search, replace)))


def test_the_fast_prompts_show_a_real_file_of_the_context_as_the_example_path():
    context = ("### svc/main.py (toàn bộ file, 3 dòng)\n`````\nx = 1\n`````\n\n"
               "### svc/tables.py, dòng 4-9 (lớp cha Table)\n`````\ny = 2\n`````")
    assert sbx.context_files(context) == ["svc/main.py", "svc/tables.py"]
    for prompt in (sbx.fast_prompt("Sửa meter", context, "pytest"),
                   sbx.fast_review_prompt("Sửa meter", "+x", context, "pytest")):
        assert "đường/dẫn" not in prompt and "svc/main.py\n<<<<<<< SEARCH" in prompt
        assert "đường dẫn thật" in prompt


def test_failing_tests_reads_the_reproduction_cases_out_of_a_pytest_run():
    path = "svc/tests/test_kite_repro.py"
    out = (f"FAILED {path}::test_a - assert 1 == 0\nFAILED {path}::test_b[none] - KeyError\n"
           f"FAILED {path}::TestX::test_c - e\n3 failed, 1 passed\n")
    assert sbx.failing_tests(out, path) == {"test_a", "test_b", "TestX::test_c"}
    assert sbx.failing_tests("FAILED tests/test_kite_repro.py::test_a - e", path) == {"test_a"}   # rootdir svc/
    assert sbx.failing_tests(out + "FAILED svc/tests/test_api.py::test_d - e\n", path) is None    # another file
    assert sbx.failing_tests(f"ERROR {path} - ImportError: x\n", path) is None                   # the whole file
    assert sbx.failing_tests("2 passed\n", path) == set()


def test_fast_context_shows_the_named_code_verbatim(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "svc").mkdir()
    (repo / "svc" / "base.py").write_text("class Table:\n    def get(self, key):\n        return key\n")
    (repo / "svc" / "models.py").write_text("from svc.base import Table\n\n\nclass Models(Table):\n"
                                            "    name = 'models'\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "svc")
    context = sbx.fast_context(repo, "Sửa average trong calc.py cho list rỗng", None)
    assert "### calc.py (toàn bộ file, 2 dòng)" in context and "return sum(xs) / len(xs) - 1" in context
    assert "|" not in context.split("`````")[1]                              # no line numbers to copy wrongly
    context = sbx.fast_context(repo, "Thêm Models.get_metadata() để đọc metadata", None)
    assert "svc/models.py, dòng 4-5" in context and "lớp cha Table" in context and "def get(self, key)" in context
    assert sbx.fast_context(repo, "Làm cho nó tốt hơn", None) == ""         # nothing located: agent explores


REPRO = """test_kite_repro.py
<<<<<<< SEARCH
=======
from calc import average


def test_empty_list_gives_zero():
    assert average([]) == 0
>>>>>>> REPLACE
"""


def answers(*texts):
    """An asker that gives these answers in turn (and records the prompts)."""
    queue, prompts = list(texts), []

    def ask(prompt):
        prompts.append(prompt)
        return queue.pop(0)
    ask.prompts = prompts
    return ask


def test_the_fast_path_fixes_a_task_with_one_model_call_and_skips_the_agent(tmp_path):
    fake = FakeDocker()
    logs: list[str] = []
    repo = make_repo(tmp_path)
    ask = answers(REPRO, FIX, "ỔN")
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average trong calc.py cho list rỗng", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "state", task_id="f1", runner=fake,
                       log=logs.append, asker=ask)
    prompts = ask.prompts
    # The reproduction test fails on the old code, then the fix passes it and the whole suite:
    # no agent session, no review session.
    assert fake.kinds() == ["repro", "quick", "test", "test"]   # last: pristine verification re-run
    assert fake.call("repro")[-1] == "python -m pytest -q test_kite_repro.py"
    assert fake.call("quick")[-1] == "python -m pytest -q test_kite_repro.py"
    assert run.verified and run.fast_path == "passed" and run.repro == "reproduced" and run.agent_status == "ok"
    assert (run.review, run.review_mode) == ("unchanged", "one_call") and len(prompts) == 3
    assert "TRƯỚC khi sửa" in prompts[0] and "test_kite_repro.py" in prompts[0]
    assert "test_empty_list_gives_zero" not in prompts[1]                 # the fix never sees the test
    assert "RÀ SOÁT cuối" in prompts[2] and "+    return sum(xs) / len(xs) if xs else 0" in prompts[2]
    patch = (tmp_path / "state" / "f1" / "result.patch").read_text()
    assert "test_empty_list_gives_zero" in patch                          # the test ships with the fix
    assert run.changed_files == ["calc.py", "test_kite_repro.py"] and "if xs else 0" in patch
    assert "<<<<<<< SEARCH" in prompts[1] and "return sum(xs) / len(xs) - 1" in prompts[1]
    assert any("đường nhanh: passed" in line and "bỏ qua agent" in line for line in logs)
    agent_log = (tmp_path / "state" / "f1" / "agent.log").read_text()
    assert "===== fast repro reproduced =====" in agent_log and "===== fast passed (1 bản) =====" in agent_log


def test_restoring_a_test_drops_its_bytecode_so_the_rerun_runs_the_restored_test(tmp_path):
    repo = make_repo(tmp_path)
    tests = repo / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_x.py").write_text("def test_x():\n    assert 1 + 2 == 3\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "t"],
                   check=True)
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    # Weakened to the same size; its bytecode (Python's and pytest's) is what a re-run would load.
    (tests / "test_x.py").write_text("def test_x():\n    assert 1 + 2 == 2\n")
    cache = tests / "__pycache__"
    cache.mkdir()
    for name in ("test_x.cpython-313.pyc", "test_x.cpython-313-pytest-8.4.2.pyc", "test_xy.cpython-313.pyc"):
        (cache / name).write_bytes(b"stale")
    sbx.restore_base_files(repo, base, ["tests/test_x.py"])
    assert "== 3" in (tests / "test_x.py").read_text()
    assert sorted(p.name for p in cache.iterdir()) == ["test_xy.cpython-313.pyc"]      # only that test's


def test_another_model_does_the_one_call_review_when_set_and_its_failure_only_skips_the_review(tmp_path, monkeypatch):
    from dataclasses import replace

    asked, down = [], []

    def asker(settings, model, *, tag, pin=None, timeout=900):
        def ask(prompt):
            asked.append((model, tag))
            if model == "claude-opus-5.5" and down:
                raise sbx.SandboxError("gateway: HTTP Error 503")
            return "ỔN" if "RÀ SOÁT cuối" in prompt else REPRO if "TRƯỚC khi sửa" in prompt else FIX
        return ask

    monkeypatch.setattr(sbx, "gateway_asker", asker)
    settings = replace(SETTINGS, review_model="claude-opus-5.5")
    _, run = run_task(tmp_path, FakeDocker(), "rv1", settings=settings)
    assert asked == [("qwen3.6", "rv1"), ("qwen3.6", "rv1"), ("claude-opus-5.5", "rv1")]
    assert run.verified and (run.review_mode, run.review, run.review_model) == ("one_call", "unchanged",
                                                                                "claude-opus-5.5")
    # The reviewer's worker is down: the passed fix stays, unreviewed, and the task does not fail.
    down.append(True)
    logs: list[str] = []
    (tmp_path / "b").mkdir()
    run = sbx.run_task(settings, repo=make_repo(tmp_path / "b"), goal="Sửa average", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "b" / "state", task_id="rv2", runner=FakeDocker(),
                       log=logs.append)
    assert run.verified and run.fast_path == "passed" and run.review == "failed"      # not an approval
    assert any("rà soát một lần gọi: không hỏi được model" in line for line in logs)


def test_the_one_call_review_can_correct_a_fast_fix_but_never_break_it(tmp_path):
    better = ("calc.py\n<<<<<<< SEARCH\n    return sum(xs) / len(xs) if xs else 0\n=======\n"
              "    return sum(xs) / len(xs) if xs else 0.0\n>>>>>>> REPLACE\n")
    fake = FakeDocker()
    _, run = run_task(tmp_path, fake, "r1", asker=answers(REPRO, FIX, better))
    assert fake.kinds() == ["repro", "quick", "test", "quick", "test", "test"]   # last: pristine verification
    assert run.review == "kept" and run.verified
    assert "else 0.0" in (tmp_path / "state" / "r1" / "result.patch").read_text()
    # The correction breaks the tests: the fast fix as it was is kept.
    (tmp_path / "b").mkdir()
    fake = FakeDocker(test_returncodes=[0, 1])
    _, run = run_task(tmp_path / "b", fake, "r2", asker=answers(REPRO, FIX, better))
    assert run.review == "reverted" and run.verified and "else 0.0" not in (tmp_path / "b" / "state" / "r2" / "result.patch").read_text()
    # The review cannot be applied or asked: nothing changes, the fast fix stands, unreviewed.
    (tmp_path / "c").mkdir()
    fake = FakeDocker()
    _, run = run_task(tmp_path / "c", fake, "r3",
                      asker=answers(REPRO, FIX, "calc.py\n<<<<<<< SEARCH\nnope\n=======\nx\n>>>>>>> REPLACE"))
    assert run.review == "failed" and run.verified and fake.kinds() == ["repro", "quick", "test", "test"]
    from dataclasses import replace
    (tmp_path / "d").mkdir()
    fake = FakeDocker()
    repo = make_repo(tmp_path / "d")
    run = sbx.run_task(replace(SETTINGS, fast_review=False), repo=repo, goal="Sửa average", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "d" / "state", task_id="r4", runner=fake,
                       log=lambda _m: None, asker=answers(REPRO, FIX))
    assert run.review_mode == "agent" and fake.kinds() == ["repro", "quick", "test", "review", "test"]


def test_a_fast_fix_that_passed_gets_the_one_call_review_even_without_a_reproduction(tmp_path):
    # Bench v6 polyglot: after a passed fast fix the agent review ran 9-29 minutes and was thrown away
    # 5 times out of 7 (it broke the solution). The one-call review reads the fix instead.
    fake = FakeDocker(repro_returncodes=[0])
    _, run = run_task(tmp_path, fake, "p1", asker=answers(REPRO, FIX, "ỔN"))
    assert (run.fast_path, run.repro, run.review_mode) == ("passed", "not_reproduced", "one_call") and run.verified
    assert fake.kinds() == ["repro", "quick", "test", "test"]   # last: pristine verification
    # No test written at all (the model answered something else): the same.
    (tmp_path / "b").mkdir()
    fake = FakeDocker()
    _, run = run_task(tmp_path / "b", fake, "p2", asker=answers("Không viết được.", FIX, "ỔN"))
    assert (run.fast_path, run.repro, run.review_mode) == ("passed", "none", "one_call")
    assert fake.kinds() == ["test"]


def test_a_reproduction_test_broken_by_its_setup_is_no_evidence_and_never_shown_to_the_agent(tmp_path):
    # Bench v4, gemma R1: the test reached real DynamoDB and failed with NoCredentialsError.
    broken = ("E   botocore.exceptions.NoCredentialsError: Unable to locate credentials\n"
              "FAILED test_kite_repro.py::test_empty_list_gives_zero - botocore...\n1 failed\n")
    fake = FakeDocker(repro_fail=broken)
    _, run = run_task(tmp_path, fake, "b1", asker=answers(REPRO, FIX, "ỔN"))
    assert (run.fast_path, run.repro, run.review_mode) == ("passed", "broken", "one_call") and run.verified
    # Not written back with the fix: only the fix is checked, then the one-call review reads it.
    assert fake.kinds() == ["repro", "test"]
    assert "test_kite_repro.py" not in run.changed_files
    # The fix fails the tests: the agent gets the fix and the failure, not the broken test.
    (tmp_path / "b").mkdir()
    fake = FakeDocker(repro_fail=broken, test_returncodes=[1, 0])
    _, run = run_task(tmp_path / "b", fake, "b2", asker=answers(REPRO, FIX))
    agent = fake.call("agent")[-1]
    assert run.fast_path == "tests_failed" and run.repro == "broken"
    assert "test_empty_list_gives_zero" not in agent and "Test tái hiện Kite đã viết" not in agent


def test_repro_outcome_tells_a_reproduction_from_a_broken_test():
    assert sbx.repro_outcome(0, "1 passed") == "not_reproduced"
    assert sbx.repro_outcome(5, "no tests ran") == "none"
    assert sbx.repro_outcome(1, "E   assert 1 == 0\n1 failed") == "reproduced"
    assert sbx.repro_outcome(1, "E   KeyError: 'name'\n1 failed") == "reproduced"          # the bug itself
    # A function the goal asks to add does not exist yet: failing on the import is the reproduction.
    assert sbx.repro_outcome(2, "E   ImportError: cannot import name 'paginate'\n1 error") == "reproduced"
    for output in ("botocore.exceptions.NoCredentialsError: Unable to locate credentials",
                   "urllib3.exceptions.NewConnectionError: Failed to establish a new connection",
                   "E       fixture 'dynamo_table' not found", "ERROR at setup of test_x",
                   "E     SyntaxError: invalid syntax"):
        assert sbx.repro_outcome(1, output) == "broken", output


def test_a_reproduction_block_without_its_file_name_still_lands_where_it_was_asked(tmp_path):
    # Bench v4, qwen R2: the answer started at "<<<<<<< SEARCH", without the file name line.
    fake = FakeDocker()
    _, run = run_task(tmp_path, fake, "n1", asker=answers(REPRO.split("\n", 1)[1], FIX, "ỔN"))
    assert run.repro == "reproduced" and run.review_mode == "one_call"
    assert fake.call("repro")[-1] == "python -m pytest -q test_kite_repro.py"


def test_a_fix_that_disagrees_with_the_reproduction_test_goes_to_the_agent(tmp_path):
    fake = FakeDocker(quick_returncodes=[1, 0],
                      quick_fail="FAILED test_kite_repro.py::test_empty_list_gives_zero - assert 1 == 0\n1 failed\n")
    logs: list[str] = []
    repo = make_repo(tmp_path)
    from dataclasses import replace
    run = sbx.run_task(replace(SETTINGS, fast_retries=0), repo=repo, goal="Sửa average trong calc.py cho list rỗng",
                       model="qwen3.6", models=["qwen3.6"], state_dir=tmp_path / "state", task_id="d1", runner=fake,
                       log=logs.append, asker=answers(REPRO, FIX))
    assert run.fast_path == "repro_failed" and run.repro == "reproduced" and run.verified
    assert fake.kinds()[:4] == ["repro", "quick", "agent", "test"]
    agent = fake.call("agent")[-1]
    assert "test tái hiện lỗi trên bản sửa" in agent and "test_empty_list_gives_zero" in agent
    assert "yêu cầu gốc mới là chuẩn" in agent and "if xs else 0" in agent          # both the test and the fix
    work = tmp_path / "state" / "d1" / "work"
    assert not (work / "test_kite_repro.py").exists() or "test_kite_repro.py" in run.changed_files
    assert any("đường nhanh: repro_failed (bản 1), test tái hiện: reproduced" in line for line in logs)



def test_a_fast_fix_written_under_the_example_path_still_lands_in_the_right_file(tmp_path):
    fake = FakeDocker()
    logs: list[str] = []
    repo = make_repo(tmp_path)
    lost = FIX.replace("calc.py\n<<<<<<<", "đường/dẫn/tới/file.py\n<<<<<<<")
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average trong calc.py cho list rỗng", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "state", task_id="p1", runner=fake,
                       log=logs.append, asker=answers(REPRO, lost, "ỔN"))
    assert run.fast_path == "passed" and run.verified and "calc.py" in run.changed_files
    assert "if xs else 0" in (tmp_path / "state" / "p1" / "work" / "calc.py").read_text()
    assert any("Kite chỉnh khối sửa" in line and "đường/dẫn/tới/file.py → calc.py" in line for line in logs)


REPRO_TWO = """test_kite_repro.py
<<<<<<< SEARCH
=======
from calc import average


def test_empty_list_gives_zero():
    assert average([]) == 0


def test_empty_list_gives_none():
    assert average([]) is None
>>>>>>> REPLACE
"""


def test_a_fix_the_repository_accepts_but_the_reproduction_partly_disputes_stays_for_the_agent(tmp_path):
    # Bench v5, R2: the reproduction test contradicted itself; the right fix passed every case but one.
    both = ("FAILED test_kite_repro.py::test_empty_list_gives_zero - ZeroDivisionError\n"
            "FAILED test_kite_repro.py::test_empty_list_gives_none - ZeroDivisionError\n2 failed\n")
    fake = FakeDocker(repro_fail=both, quick_returncodes=[1, 0],
                      quick_fail="FAILED test_kite_repro.py::test_empty_list_gives_none - assert 0 is None\n"
                                 "1 failed, 1 passed\n")
    logs: list[str] = []
    repo = make_repo(tmp_path)
    ask = answers(REPRO_TWO, FIX, "ỔN")
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average trong calc.py cho list rỗng", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "state", task_id="p2", runner=fake,
                       log=logs.append, asker=ask)
    # The repository's tests ran without the reproduction test (and passed), then no retry: the agent,
    # then the one-call review of its small patch.
    assert fake.kinds() == ["repro", "quick", "test", "agent", "quick", "test", "test"]   # last: pristine verification
    assert run.fast_path == "repro_disputed" and run.fast_attempts == 1 and len(ask.prompts) == 3
    assert "Đây là bước RÀ SOÁT cuối" in ask.prompts[-1]
    agent = fake.call("agent")[-1]
    assert "GIỮ nó trong /work" in agent and "test_empty_list_gives_none" in agent and "CÓ THỂ SAI" in agent
    assert "qua 1 ca từng lỗi trên code cũ (test_empty_list_gives_zero)" in agent and "if xs else 0" in agent
    # The agent starts from the fix and the test, and its first test run is the disputed case.
    assert [c for c in fake.calls if fake.kind(c) == "quick"][1][-1].startswith(
        "python -m pytest -q test_kite_repro.py::test_empty_list_gives_none")
    assert run.verified and "test_kite_repro.py" in run.changed_files
    assert any("đường nhanh: repro_disputed (bản 1)" in line for line in logs)


def test_a_fix_is_not_disputed_when_it_breaks_a_case_or_fails_without_the_reproduction(tmp_path):
    repo = make_repo(tmp_path)
    before = ("FAILED test_kite_repro.py::test_empty_list_gives_zero - ZeroDivisionError\n"
              "FAILED test_kite_repro.py::test_empty_list_gives_none - ZeroDivisionError\n")
    one = "FAILED test_kite_repro.py::test_empty_list_gives_none - assert 0 is None\n"
    for name, after, repo_code, status in (
            ("same", before, 0, "repro_failed"),             # nothing it was meant to fix got better
            ("other", one + "FAILED test_calc.py::test_x - e\n", 0, "repro_failed"),   # another test fails too
            ("suite", one, 1, "repro_failed"),               # the repository's tests fail without the repro
            ("split", one, 0, "repro_disputed"),
            # The whole reproduction passes, an existing test fails by name: kept for the agent (v6b R1).
            ("old", "FAILED test_calc.py::test_old_behaviour - assert 0 == 1\n", 0, "old_tests_failed"),
            # A test file that does not even import: the code is broken, nothing to keep.
            ("broken", "ERROR test_calc.py - ImportError\n", 0, "tests_failed")):
        workspace = tmp_path / name
        subprocess.run(["git", "clone", "-q", str(repo), str(workspace)], check=True)
        runs = []

        def run_tests(after_label, _after=after, _code=repo_code):
            runs.append(after_label)
            if after_label.endswith("-repo"):
                assert not (workspace / "test_kite_repro.py").exists()
                return _code, "x", "pytest"
            return 1, _after, "pytest"

        result = sbx.fast_path(workspace, "Sửa average trong calc.py cho list rỗng", None, answers(REPRO_TWO, FIX),
                               test_command="python -m pytest -q", check="", template="python -m pytest -q {tests}",
                               run_tests=run_tests, run_check=lambda label: (None, "", ""),
                               run_one=lambda kind, command: (1, before), retries=0)
        assert result.status == status, name
        kept = (workspace / "test_kite_repro.py").exists(), "if xs else 0" in (workspace / "calc.py").read_text()
        assert kept == ((True, True) if status in ("repro_disputed", "old_tests_failed") else (False, False)), name
        if status == "old_tests_failed":
            assert "test_calc.py::test_old_behaviour" in result.note and "sửa test đó theo hành vi mới" in result.note


def test_a_fix_that_passes_the_reproduction_but_breaks_an_old_test_stays_for_the_agent(tmp_path):
    # Bench v6b, R1 (an unknown id answers 404 now): the fix passed the reproduction, the old test that
    # asserted the old answer failed, and two candidates plus 280 s test runs went to waste before the
    # agent wrote the fix again from scratch. Now the fix and the test stay; the agent settles the old test.
    fake = FakeDocker(test_returncodes=[1, 0])
    logs: list[str] = []
    repo = make_repo(tmp_path)
    (repo / "test_calc.py").write_text("from calc import average\n\n\ndef test_empty():\n    assert average([]) == -1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "old behaviour")
    ask = answers(REPRO, FIX, "ỔN")
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average trong calc.py cho list rỗng", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "state", task_id="o1", runner=fake,
                       log=logs.append, asker=ask)
    assert fake.kinds() == ["repro", "quick", "test", "agent", "quick", "test", "test"]   # last: pristine verification
    assert run.fast_path == "old_tests_failed" and run.fast_attempts == 1 and run.verified
    agent = fake.call("agent")[-1]
    assert "GIỮ nó trong /work" in agent and "test CÓ SẴN của repo lỗi: test_calc.py::test_empty" in agent
    assert "sửa CODE cho test đó qua lại" in agent and "if xs else 0" in agent
    # The agent starts from the fix with the reproduction test still in the clone.
    assert "test_kite_repro.py" in run.changed_files
    assert [c for c in fake.calls if fake.kind(c) == "quick"][1][-1].startswith(
        "python -m pytest -q test_calc.py::test_empty")
    assert any("old_tests_failed (bản 1)" in line and "agent xem các test có sẵn đang lỗi" in line
               for line in logs)
    assert "Đây là bước RÀ SOÁT cuối" in ask.prompts[-1] and len(ask.prompts) == 3


def test_the_reproduction_test_goes_next_to_the_tests_of_the_named_code(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "svc" / "tests").mkdir(parents=True)
    (repo / "svc" / "app.py").write_text("def handler():\n    return 1\n")
    (repo / "svc" / "tests" / "test_app.py").write_text("def test_x():\n    pass\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "svc")
    assert sbx.repro_path(repo, "Sửa handler trong svc/app.py", None) == "svc/tests/test_kite_repro.py"
    (repo / "svc" / "tests" / "test_kite_repro.py").write_text("")
    assert sbx.repro_path(repo, "Sửa handler trong svc/app.py", None) == "svc/tests/test_kite_repro_2.py"
    assert sbx.repro_path(repo, "Sửa average", None) == "test_kite_repro.py"


def test_a_fast_fix_that_fails_the_tests_is_dropped_and_the_agent_is_told(tmp_path):
    # Both candidates fail the tests (the second was told why the first failed): the agent takes over.
    from dataclasses import replace

    fake = FakeDocker(test_returncodes=[1, 1, 0])
    prompts = []
    _, run = run_task(tmp_path, fake, "f2", replace(SETTINGS, fast_retries=1),
                      asker=lambda prompt: prompts.append(prompt) or FIX)
    assert fake.kinds()[:4] == ["test", "test", "agent", "test"]
    assert run.fast_path == "tests_failed" and run.fast_attempts == 2 and run.verified and run.fix_rounds_used == 0
    assert "LẦN THỬ TRƯỚC CỦA KITE CHƯA ĐẠT" in prompts[-2] and "ZeroDivisionError" in prompts[-2]
    assert "LẦN THỬ TRƯỚC" not in prompts[-3]
    # The agent's patch is small and passes: a one-call review, not a second agent session.
    assert "Đây là bước RÀ SOÁT cuối" in prompts[-1] and run.review_mode == "one_call" and "review" not in [
        fake.kind(c) for c in fake.calls]
    agent = fake.call("agent")[-1]
    assert "Kite đã thử một bản sửa nhanh" in agent and "test của Kite lỗi" in agent and "if xs else 0" in agent
    assert "ZeroDivisionError" in agent                                       # what the tests said
    # The clone went back before the agent ran: the agent's own edit is what the patch holds.
    assert run.changed_files == ["calc.py"]


def test_a_second_candidate_told_why_the_first_failed_can_still_spare_the_agent(tmp_path):
    from dataclasses import replace

    fake = FakeDocker(test_returncodes=[1, 0])
    prompts = []
    _, run = run_task(tmp_path, fake, "f3", replace(SETTINGS, fast_retries=1),
                      asker=lambda prompt: prompts.append(prompt) or FIX)
    assert run.fast_path == "passed" and run.fast_attempts == 2 and run.verified
    assert fake.kinds() == ["test", "test"]     # passed: the one-call review, no agent
    assert "LẦN THỬ TRƯỚC CỦA KITE CHƯA ĐẠT" in prompts[-2] and "RÀ SOÁT cuối" in prompts[-1]


def test_a_retry_after_a_failed_reproduction_never_shows_the_test(tmp_path):
    fake = FakeDocker(quick_returncodes=[1, 1, 0],
                      quick_fail="FAILED test_kite_repro.py::test_empty_list_gives_zero - assert 1 == 0\n1 failed\n")
    from dataclasses import replace

    ask = answers(REPRO, FIX, FIX)
    _, run = run_task(tmp_path, fake, "f4", replace(SETTINGS, fast_retries=1), asker=ask)
    assert run.fast_path == "repro_failed" and run.fast_attempts == 2
    retry = ask.prompts[2]
    assert "kiểm tra độc lập Kite viết từ yêu cầu vẫn lỗi" in retry and "if xs else 0" in retry   # the tried diff
    assert "test_empty_list_gives_zero" not in retry and "assert 1 == 0" not in retry          # never the test
    assert fake.kinds()[:4] == ["repro", "quick", "quick", "agent"]


def test_best_of_n_checks_a_second_workers_candidate_when_the_first_fails(tmp_path):

    bad = FIX.replace("if xs else 0", "if xs else 1")
    fake = FakeDocker(quick_returncodes=[1, 0],
                      quick_fail="FAILED test_kite_repro.py::test_empty_list_gives_zero - assert 1 == 0\n1 failed\n")
    repo = make_repo(tmp_path)
    workspace = tmp_path / "w"
    subprocess.run(["git", "clone", "-q", str(repo), str(workspace)], check=True)
    main, helper = answers(REPRO, bad), answers(FIX)
    calls, notes = [], []

    def run_tests(after):
        calls.append(after)
        code = fake.quick_returncodes.pop(0)
        return code, ("1 passed" if code == 0 else fake.quick_fail), "pytest"

    result = sbx.fast_path(workspace, "Sửa average trong calc.py cho list rỗng", None, main,
                           test_command="python -m pytest -q", check="", template="python -m pytest -q {tests}",
                           run_tests=run_tests, run_check=lambda after: (None, "", ""),
                           run_one=lambda kind, command: (1, "FAILED test_kite_repro.py::t - assert 1 == 0"),
                           helpers=[helper], retries=1, progress=notes.append)
    # The main worker's candidate fails the reproduction; the helper's, written at the same time, passes.
    assert result.status == "passed" and result.attempts == 2 and calls == ["fast", "fast2"]
    assert "if xs else 0" in (workspace / "calc.py").read_text()
    assert len(main.prompts) == 2 and len(helper.prompts) == 1 and helper.prompts[0] == main.prompts[1]
    assert result.log == ["đường nhanh, bản 1/3: repro_failed", "đường nhanh, bản 2/3: passed"]
    assert notes == ["test tái hiện viết từ yêu cầu: lỗi trên code cũ, đúng như mong đợi",
                     "bản sửa 1/3: trượt test tái hiện", "bản sửa 2/3: qua hết test"]


@pytest.mark.idle_helpers
def test_idle_helpers_are_other_idle_workers_with_the_model_loaded(monkeypatch):
    import json as _json
    from dataclasses import replace

    class Response:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def read(self):
            return _json.dumps({"workers": [
                {"worker_id": "kaggle-han", "alive": True, "busy": False, "loaded_model": "qwen3.6"},
                {"worker_id": "kaggle-an", "alive": True, "busy": False, "loaded_model": "qwen3.6"},
                {"worker_id": "kaggle-x", "alive": True, "busy": True, "loaded_model": "qwen3.6"},
                {"worker_id": "kaggle-y", "alive": True, "busy": False, "loaded_model": "gemma4-26b"},
            ]}).encode()

    seen = []
    monkeypatch.setattr(sbx.urllib.request, "urlopen", lambda url, timeout: seen.append(url) or Response())
    settings = replace(SETTINGS, host_gateway_url="http://127.0.0.1:8787/v1")
    assert sbx.idle_helpers(settings, "qwen3.6", exclude="kaggle-han") == ["kaggle-an"]
    assert seen == ["http://127.0.0.1:8787/status"]
    assert sbx.idle_helpers(settings, "qwen3.6", exclude=None) == []             # unpinned: never
    assert sbx.idle_helpers(replace(settings, fast_parallel=False), "qwen3.6", exclude="kaggle-han") == []


def test_the_fast_path_steps_aside_when_it_cannot_help(tmp_path):
    for task_id, answer, status in (("f3", "CẦN_AGENT: cần xem thêm file cấu hình", "declined"),
                                    ("f4", "calc.py\n<<<<<<< SEARCH\nno such line\n=======\nx\n>>>>>>> REPLACE",
                                     "not_applied")):
        (tmp_path / task_id).mkdir()
        fake = FakeDocker()
        _, run = run_task(tmp_path / task_id, fake, task_id, asker=lambda prompt, a=answer: a)
        assert run.fast_path == status and fake.kinds()[0] == "agent" and run.verified
        assert ("không áp được" in fake.call("agent")[-1]) == (status == "not_applied")

    def down(prompt):
        raise sbx.SandboxError("gateway: connection refused")

    (tmp_path / "f7").mkdir()
    repo = make_repo(tmp_path / "f7")
    (repo / "test_calc.py").write_text("def test_x():\n    assert False\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "tests")
    fake = FakeDocker()
    cheat = "test_calc.py\n<<<<<<< SEARCH\n    assert False\n=======\n    assert True\n>>>>>>> REPLACE\n"
    run = sbx.run_task(SETTINGS, repo=repo, goal="Sửa average trong calc.py", model="qwen3.6", models=["qwen3.6"],
                       state_dir=tmp_path / "state7", task_id="f7", runner=fake, log=lambda _m: None,
                       asker=lambda p: FIX + cheat)
    assert run.fast_path == "not_applied" and "sửa test có sẵn" in fake.call("agent")[-1]
    assert "assert False" in (tmp_path / "state7" / "f7" / "work" / "test_calc.py").read_text()

    (tmp_path / "f5").mkdir()
    fake = FakeDocker()
    _, run = run_task(tmp_path / "f5", fake, "f5", asker=down)
    assert run.fast_path == "error" and run.verified and fake.kinds()[0] == "agent"
    from dataclasses import replace
    (tmp_path / "f6").mkdir()
    fake = FakeDocker()
    called = []
    repo = make_repo(tmp_path / "f6")
    run = sbx.run_task(replace(SETTINGS, fast_path=False), repo=repo, goal="Sửa average", model="qwen3.6",
                       models=["qwen3.6"], state_dir=tmp_path / "state6", task_id="f6", runner=fake,
                       log=lambda _m: None, asker=lambda p: called.append(p) or FIX)
    assert run.fast_path == "off" and not called


@pytest.mark.gateway_asker
def test_gateway_asker_sends_one_tagged_request(monkeypatch):
    import json as _json
    real = sbx.gateway_asker
    seen = {}

    class Response:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def read(self): return self.body

    def urlopen(request, timeout):
        seen.update(url=request.full_url, headers=dict(request.header_items()), body=_json.loads(request.data))
        return Response(_json.dumps({"choices": [{"message": {"content": FIX}}]}).encode())

    from dataclasses import replace
    monkeypatch.setattr(sbx.urllib.request, "urlopen", urlopen)
    ask = real(replace(SETTINGS, host_gateway_url="http://127.0.0.1:8787/v1"), "qwen3.6", tag="t-1", pin="kaggle-han")
    assert ask("hi") == FIX and seen["url"] == "http://127.0.0.1:8787/v1/chat/completions"
    assert seen["headers"]["X-kite-task"] == "t-1" and seen["headers"]["X-kite-worker"] == "kaggle-han"
    assert seen["body"]["model"] == "qwen3.6" and seen["body"]["max_tokens"] == sbx.FAST_MAX_TOKENS == 16384
    assert "temperature" not in seen["body"]          # unset: the worker's own default
    real(replace(SETTINGS, host_gateway_url="http://127.0.0.1:8787/v1", temperature=0.0), "qwen3.6", tag="t")("hi")
    assert seen["body"]["temperature"] == 0.0         # bench run --temperature 0, as Aider's benchmark

    # All the tokens went to thinking (bench v4: 3 of 17 requests): say so instead of an empty answer.
    def thought_only(request, timeout):
        return Response(_json.dumps({"choices": [{"message": {"content": "", "reasoning_content": "x" * 99},
                                                  "finish_reason": "length"}]}).encode())

    monkeypatch.setattr(sbx.urllib.request, "urlopen", thought_only)
    with pytest.raises(sbx.SandboxError, match="thinking and gave no answer"):
        ask("hi")

    # Cut after the blocks: what arrived is still used (complete blocks apply, a cut one is rejected).
    def cut(request, timeout):
        return Response(_json.dumps({"choices": [{"message": {"content": FIX + "\nGiải thích"},
                                                  "finish_reason": "length"}]}).encode())

    monkeypatch.setattr(sbx.urllib.request, "urlopen", cut)
    assert ask("hi").startswith(FIX)


def test_changed_existing_tests_are_flagged_for_the_review(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "test_calc.py").write_text("def test_empty():\n    assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "tests")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "test_calc.py").write_text("def test_empty():\n    pass\n")
    (repo / "test_new.py").write_text("def test_new():\n    pass\n")
    git(repo, "add", "-A")
    assert sbx.edited_tests(repo, base) == ["test_calc.py"]          # new tests are fine
    prompt = sbx.review_prompt("g", "pytest", edited=["test_calc.py"])
    assert "Bạn đã sửa hoặc xóa test có sẵn: test_calc.py" in prompt and "trả file test về như cũ" in prompt
    assert "Bạn đã sửa hoặc xóa" not in sbx.review_prompt("g", "pytest")


def test_adding_tests_to_an_existing_test_file_is_allowed_but_changing_or_skipping_tests_is_not(tmp_path):
    # Full-test day, step 2: "add tests" put new functions into services/agent/tests/test_cli.py; the fast
    # path refused any change to an existing test file and the task went to the agent (about 20 minutes).
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "calc.py").write_text("def average(xs):\n    return sum(xs) / len(xs)\n")
    (repo / "tests" / "test_calc.py").write_text("from calc import average\n\n\ndef test_one():\n"
                                                 "    assert average([2]) == 2\n")
    (repo / "tests" / "conftest.py").write_text("")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "i"],
                   check=True)
    added = ("calc.py\n<<<<<<< SEARCH\n    return sum(xs) / len(xs)\n=======\n"
             "    return sum(xs) / len(xs) if xs else 0\n>>>>>>> REPLACE\n\n"
             "tests/test_calc.py\n<<<<<<< SEARCH\n    assert average([2]) == 2\n=======\n    assert average([2]) == 2\n"
             "\n\ndef test_empty():\n    assert average([]) == 0\n>>>>>>> REPLACE\n")
    fast = sbx.fast_apply(repo, added)
    assert fast.status == "applied" and set(fast.files) == {"calc.py", "tests/test_calc.py"}
    sbx.restore_tree(repo, fast.before)
    changed = added.replace("    assert average([2]) == 2\n\n\ndef test_empty", "    assert average([2]) > 0\n\n\ndef test_empty")
    assert sbx.fast_apply(repo, changed).reason.startswith("sửa test có sẵn (tests/test_calc.py)")
    skipping = ("tests/conftest.py\n<<<<<<< SEARCH\n=======\nimport pytest\n>>>>>>> REPLACE\n")
    # An empty conftest.py exists: a block "creating" it is refused by editblocks; an edit is refused as a test edit.
    (repo / "tests" / "conftest.py").write_text("import os\n")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qam", "c"],
                   check=True)
    hook = ("tests/conftest.py\n<<<<<<< SEARCH\nimport os\n=======\nimport os\n\n\ndef pytest_collection_modifyitems"
            "(items):\n    items.clear()\n>>>>>>> REPLACE\n")
    assert "conftest.py" in sbx.fast_apply(repo, hook).reason
    assert sbx.fast_apply(repo, skipping).status == "not_applied"


def test_an_answer_that_stops_before_replace_or_names_no_file_still_applies(tmp_path):
    # Bench v6 polyglot: "an edit block is not closed or has no file name" lost a fast try on
    # phone-number, zebra-puzzle, beer-song and book-store.
    from kite import editblocks as eb

    (tmp_path / "phone_number.py").write_text("class PhoneNumber:\n    pass\n")
    unclosed = ("phone_number.py\n```python\n<<<<<<< SEARCH\nclass PhoneNumber:\n    pass\n=======\n"
                "class PhoneNumber:\n    def __init__(self, number):\n        self.number = number\n```\n")
    blocks = eb.parse(unclosed)
    assert blocks[0].replace == "class PhoneNumber:\n    def __init__(self, number):\n        self.number = number"
    nameless = "<<<<<<< SEARCH\nclass PhoneNumber:\n    pass\n=======\nclass PhoneNumber:\n    x = 1\n>>>>>>> REPLACE\n"
    with pytest.raises(eb.EditError, match="no file name"):
        eb.parse(nameless)
    assert eb.parse(nameless, default_path="phone_number.py")[0].path == "phone_number.py"
    # Still refused: a block cut before its ======= line, or one that runs into the next block.
    with pytest.raises(eb.EditError, match="no ======= line"):
        eb.parse("a.py\n<<<<<<< SEARCH\nx = 1\n")
    with pytest.raises(eb.EditError, match="not closed"):
        eb.parse("a.py\n<<<<<<< SEARCH\nx\n=======\ny\na.py\n<<<<<<< SEARCH\nz\n=======\nw\n>>>>>>> REPLACE\n")
    # The fast path gives a nameless block the one code file the model was shown.
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    attempt = sbx.fast_apply(tmp_path, nameless, 10, shown=["phone_number.py", "phone_number_test.py"])
    assert attempt.status == "applied" and "x = 1" in (tmp_path / "phone_number.py").read_text()
