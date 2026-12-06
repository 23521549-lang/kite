"""V5-10 — tấn công importer bench: file rỗng, sai định dạng, zip traversal,
link chết, trùng id, thiếu trục, file quá lớn.

Mỗi ca phải đạt 4 điều: lỗi rõ ràng (400/skip có lý do), không nạp nửa vời
(không để lại thư mục bài hỏng, không đăng ký bộ rỗng), không ghi file ngoài
thư mục bench, số đếm sau import khớp task hợp lệ thật (create response ==
GET /sets task_count_loaded == task thật trên đĩa).
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
import threading

import pytest
import yaml

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import bench_importers as bi  # noqa: E402
from poc.kaggle_worker.web import bench_api  # noqa: E402
from poc.kaggle_worker.web.bench_api import create_router  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "bench"


class FakeOps:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.db_path = None

    async def logged(self, tool, method, *args, **kwargs):
        return await method(*args, **kwargs)

    async def bench_start(self, **kwargs):
        return {"started": True, "out": ""}


@pytest.fixture
def site(tmp_path):
    ops = FakeOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)
    app = FastAPI()
    app.include_router(create_router(ctx, lambda request: SimpleNamespace(id="han"),
                                     lambda *args: None))
    return {"client": TestClient(app, raise_server_exceptions=False),
            "path": tmp_path}


def _sets(client) -> dict:
    response = client.get("/api/bench/sets")
    assert response.status_code == 200, response.text
    return {s["id"]: s for s in response.json()["sets"]}


def _disk_task_ids(state: Path) -> list[str]:
    root = state / "bench-tasks"
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir())


def _assert_counts_match(site, body) -> None:
    """Create response, set list and the disk must agree on the count."""
    entry = _sets(site["client"])[body["id"]]
    assert entry["task_count_loaded"] == body["imported"] == len(body["task_ids"])
    detail = site["client"].get(f"/api/bench/sets/{body['id']}").json()
    assert sorted(t["id"] for t in detail["tasks"]) == sorted(body["task_ids"])
    assert _disk_task_ids(site["path"]) == sorted(body["task_ids"])


def _v1_task(task_id: str = "bai-1", **overrides) -> dict:
    task = {"id": task_id, "goal": "Viết hàm cộng hai số.", "kind": "code",
            "language": "vi", "axis": "Coding", "difficulty": "easy",
            "timeouts": {"agent": 600, "test": 300}, "environment": {},
            "files": {"add.py": "def add(a, b):\n    raise NotImplementedError\n"},
            "tests": {"test_add.py": "from add import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"}}
    task.update(overrides)
    return task


def _post_json(site, payload, filename="bo.json"):
    if not isinstance(payload, (str, bytes)):
        payload = json.dumps(payload)
    return site["client"].post(
        "/api/bench/sets", files={"file": (filename, payload, "application/json")})


def _tb_entries(name: str, overrides: dict | None = None) -> list[tuple[str, bytes]]:
    src = FIXTURES / "tb-hello"
    entries = []
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        if path.name == "task.yaml" and overrides:
            doc = yaml.safe_load(data.decode("utf-8"))
            doc.update(overrides)
            data = yaml.safe_dump(doc, allow_unicode=True).encode("utf-8")
        entries.append((f"{name}/{path.relative_to(src)}", data))
    return entries


def _zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def _post_zip(site, entries, filename="bo.zip"):
    return site["client"].post(
        "/api/bench/sets",
        files={"file": (filename, _zip_bytes(entries), "application/zip")})


def _v1_zip_entries(folder: str, task: dict) -> list[tuple[str, bytes]]:
    entries = [(f"{folder}/task.yaml",
                yaml.safe_dump(task, allow_unicode=True).encode("utf-8"))]
    entries.append((f"{folder}/files/add.py", b"def add(a, b):\n    return a + b\n"))
    entries.append((f"{folder}/tests/test_add.py",
                    b"from add import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"))
    return entries


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True)


def _make_checkout(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "sample-calc"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "def mean(values):\n    return sum(values) / len(values)\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "from calc import mean\n\n\ndef test_mean():\n    assert mean([2, 4]) == 3\n",
        encoding="utf-8")
    _git("init", "-q", cwd=repo)
    _git("-c", "user.name=kite-bench", "-c", "user.email=bench@kite.local",
         "add", "-A", cwd=repo)
    _git("-c", "user.name=kite-bench", "-c", "user.email=bench@kite.local",
         "commit", "-qm", "base", cwd=repo)
    return repo, _git("rev-parse", "HEAD", cwd=repo).stdout.strip()


def _swe_instance(base_commit: str, **overrides) -> dict:
    instance = json.loads((FIXTURES / "swe-mini-instance.json").read_text(encoding="utf-8"))
    instance["base_commit"] = base_commit
    instance.update(overrides)
    return instance


# ------------------------------------------------------------------ file rỗng
def test_empty_files_are_refused_with_reason(site):
    for filename, payload in (("bo.json", b""), ("bo.zip", b""), ("bo.md", b""),
                              ("bo.json", b"[]"), ("bo.md", b"# chi co tieu de\n")):
        response = site["client"].post(
            "/api/bench/sets", files={"file": (filename, payload, "application/octet-stream")})
        assert response.status_code == 400, (filename, response.text)
        assert response.json()["detail"]  # lý do rõ ràng, không rỗng
    assert _disk_task_ids(site["path"]) == []
    assert [s for s in _sets(site["client"]).values() if s["kind"] == "custom"] == []


def test_zip_with_no_entries_is_refused(site):
    response = _post_zip(site, [])
    assert response.status_code == 400
    assert "thư mục bài" in response.json()["detail"]
    assert _disk_task_ids(site["path"]) == []


def test_zip_task_yaml_at_root_says_wrap_in_folder(site):
    entries = [(name.split("/", 1)[1], data) for name, data in _tb_entries("x")]
    response = _post_zip(site, entries)
    assert response.status_code == 400
    assert "thư mục con" in response.json()["detail"]
    assert _disk_task_ids(site["path"]) == []


def test_zip_root_task_yaml_does_not_block_subfolder_tasks(site):
    entries = [("task.yaml", b"instruction: bai o goc\n")] + _tb_entries("tb-good")
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["tb-good"] and body["task_count"] == 2
    assert body["skipped"][0]["task_id"] == "(gốc zip)"
    _assert_counts_match(site, body)


# ------------------------------------------------------------ sai định dạng
def test_wrong_format_files_are_refused(site):
    cases = [
        ("bo.json", b"{khong phai json"),
        ("bo.json", b'{"foo": 1}'),
        ("bo.json", b'[{"id": "x"}]'),  # thiếu goal/kind
        ("bo.zip", b"day khong phai zip"),
        ("bo.json", b"\xff\xfe\x00binary"),
    ]
    for filename, payload in cases:
        response = site["client"].post(
            "/api/bench/sets", files={"file": (filename, payload, "application/octet-stream")})
        assert response.status_code == 400, (payload, response.text)
    assert _disk_task_ids(site["path"]) == []


def test_zip_with_broken_yaml_skips_that_task_not_500(site):
    entries = _tb_entries("tb-good")
    entries.append(("tb-bad/task.yaml", b"instruction: [chua dong ngoac\n"))
    entries.append(("tb-bad/Dockerfile", b"FROM scratch\n"))
    entries.append(("tb-bad/tests/test_x.py", b"def test_x():\n    assert True\n"))
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["status"] == "partial"
    assert body["skipped"][0]["task_id"] == "tb-bad"
    assert "task.yaml" in body["skipped"][0]["reason"]
    _assert_counts_match(site, body)


def test_zip_with_yaml_list_task_yaml_is_skipped(site):
    entries = _tb_entries("tb-good")
    entries.append(("tb-list/task.yaml", b"- chi la\n- danh sach\n"))
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1
    assert body["skipped"][0]["task_id"] == "tb-list" and body["skipped"][0]["reason"]
    _assert_counts_match(site, body)


def test_json_v1_files_must_be_a_mapping_of_text(site):
    bad_shape = _v1_task("bai-shape", files=["add.py"])
    bad_content = _v1_task("bai-content", files={"add.py": {"nested": 1}})
    response = _post_json(site, [bad_shape, bad_content, _v1_task("bai-good")])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["task_ids"] == ["bai-good"]
    reasons = {row["task_id"]: row["reason"] for row in body["skipped"]}
    assert "files" in reasons["bai-shape"]
    assert "files" in reasons["bai-content"]
    _assert_counts_match(site, body)


# ------------------------------------------------------------- path traversal
def test_zip_traversal_members_are_refused(site):
    for evil in ("../evil.py", "tb-hello/../../evil.py", "/tmp/evil.py",
                 "..\\evil.py", "tb-hello/tests/../../evil.py"):
        entries = _tb_entries("tb-hello") + [(evil, b"pwned\n")]
        response = _post_zip(site, entries)
        assert response.status_code == 400, (evil, response.text)
        assert "evil.py" in response.json()["detail"]
        assert _disk_task_ids(site["path"]) == []
        assert not (site["path"] / "evil.py").exists()
        assert not Path("/tmp/evil.py").exists()


def test_zip_symlink_member_is_refused(site):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in _tb_entries("tb-hello"):
            archive.writestr(name, data)
        info = zipfile.ZipInfo("tb-hello/tests/link.py")
        info.external_attr = 0o120777 << 16  # symlink
        archive.writestr(info, "/etc/passwd")
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("bo.zip", buffer.getvalue(), "application/zip")})
    assert response.status_code == 400, response.text
    assert "link.py" in response.json()["detail"]
    assert _disk_task_ids(site["path"]) == []


def test_zip_duplicate_file_entries_are_refused(site):
    entries = _tb_entries("tb-hello")
    entries.append(("tb-hello/task.yaml", b"instruction: ban ghi de\n"))
    response = _post_zip(site, entries)
    assert response.status_code == 400, response.text
    assert "task.yaml" in response.json()["detail"]
    assert _disk_task_ids(site["path"]) == []


def test_json_v1_traversal_paths_write_nothing_outside(site):
    evil = _v1_task("bai-evil",
                    files={"../../../pwned.txt": "pwned"},
                    tests={"../task.yaml": "id: bi-ghi-de\n"})
    response = _post_json(site, [evil, _v1_task("bai-good")])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-good"]
    reason = body["skipped"][0]["reason"]
    assert "pwned.txt" in reason or "task.yaml" in reason
    assert not (site["path"] / "pwned.txt").exists()
    assert not (site["path"] / "bench-tasks" / "pwned.txt").exists()
    assert _disk_task_ids(site["path"]) == ["bai-good"]
    _assert_counts_match(site, body)


def test_json_v1_absolute_and_backslash_paths_are_refused(site):
    for bad in ("/tmp/pwned.txt", "..\\..\\pwned.txt", "a/../../pwned.txt"):
        task = _v1_task("bai-x", files={bad: "pwned"})
        response = _post_json(site, [task])
        assert response.status_code == 400, (bad, response.text)
        assert _disk_task_ids(site["path"]) == []
        assert not Path("/tmp/pwned.txt").exists()


def test_json_v1_duplicate_normalized_paths_are_refused(site):
    task = _v1_task("bai-dup-path", files={"a/b.py": "1", "a//b.py": "2"})
    response = _post_json(site, [task])
    assert response.status_code == 400, response.text
    assert _disk_task_ids(site["path"]) == []


def test_importer_task_id_traversal_is_skipped(tmp_path):
    src = tmp_path / "tb-src"
    shutil.copytree(FIXTURES / "tb-hello", src)
    result = bi.import_terminal_bench(src, tmp_path / "out", task_id="../../evil")
    assert result.skipped and result.reason
    assert not (tmp_path / "evil").exists()
    assert _disk_task_ids(tmp_path) == [] or not (tmp_path / "out").exists() \
        or list((tmp_path / "out").iterdir()) == []


def test_swe_instance_id_traversal_is_skipped(tmp_path):
    repo, sha = _make_checkout(tmp_path)
    instance = _swe_instance(sha, instance_id="../../evil")
    result = bi.import_swebench(instance, tmp_path / "out",
                                timeouts={"agent": 600, "test": 300}, repo_checkout=repo)
    assert result.skipped and result.reason
    assert not (tmp_path / "evil").exists()


def test_swe_test_patch_traversal_path_is_skipped(tmp_path):
    repo, sha = _make_checkout(tmp_path)
    patch = ("diff --git a/../../evil.py b/../../evil.py\n"
             "--- a/../../evil.py\n+++ b/../../evil.py\n"
             "@@ -0,0 +1 @@\n+pwned\n")
    instance = _swe_instance(sha, test_patch=patch)
    result = bi.import_swebench(instance, tmp_path / "out",
                                timeouts={"agent": 600, "test": 300}, repo_checkout=repo)
    assert result.skipped and result.reason
    assert not (tmp_path / "evil.py").exists()
    assert not (tmp_path / "out" / "sample__calc-1").exists()


# ---------------------------------------------------------------- link chết
class _Handler(BaseHTTPRequestHandler):
    payload = b""
    status = 200

    def do_GET(self):  # noqa: N802 - http.server API
        self.send_response(self.status)
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_dead_and_404_links_fail_clearly(site, http_server, monkeypatch):
    # Server fixture bind 127.0.0.1 (loopback) — từ quyết 05/12 loopback
    # bị chặn như mọi IP nội bộ, nên tắt điểm kiểm IP cho đúng test này
    # để kiểm đường 404/link chết; cổng IP được kiểm thật ở
    # test_bench_api (test_download_refuses_* / test_private_host_*).
    monkeypatch.setattr(bench_api, "_refuse_private_host", lambda url: None)
    _Handler.status = 404
    _Handler.payload = b"not found"
    response = site["client"].post("/api/bench/sets",
                                   data={"link": f"{http_server}/bo.json"})
    assert response.status_code == 400
    assert "404" in response.json()["detail"]
    response = site["client"].post("/api/bench/sets",
                                   data={"link": "http://127.0.0.1:1/bo.json"})
    assert response.status_code == 400
    assert "thất bại" in response.json()["detail"]
    assert _disk_task_ids(site["path"]) == []
    assert [s for s in _sets(site["client"]).values() if s["kind"] == "custom"] == []


def test_link_serving_garbage_is_refused(site, http_server, monkeypatch):
    # Loopback fixture: tắt điểm kiểm IP cho đúng test này (lý do như
    # test_dead_and_404_links_fail_clearly) để kiểm đường nội dung rác.
    monkeypatch.setattr(bench_api, "_refuse_private_host", lambda url: None)
    _Handler.status = 200
    _Handler.payload = b"<html>trang loi 404 mem</html>"
    response = site["client"].post("/api/bench/sets",
                                   data={"link": f"{http_server}/bo"})
    assert response.status_code == 400
    assert _disk_task_ids(site["path"]) == []


def test_download_over_size_cap_is_refused(site, http_server, monkeypatch):
    # Loopback fixture: tắt điểm kiểm IP cho đúng test này (lý do như
    # test_dead_and_404_links_fail_clearly) để kiểm trần kích thước.
    monkeypatch.setattr(bench_api, "_refuse_private_host", lambda url: None)
    monkeypatch.setattr(bench_api, "MAX_DOWNLOAD_BYTES", 1024)
    _Handler.status = 200
    _Handler.payload = b"x" * 4096
    response = site["client"].post("/api/bench/sets",
                                   data={"link": f"{http_server}/bo.json"})
    assert response.status_code == 400
    assert "quá lớn" in response.json()["detail"]


# ------------------------------------------------------------------ trùng id
def test_json_v1_duplicate_id_counts_once(site):
    response = _post_json(site, [_v1_task("bai-1"), _v1_task("bai-1"), _v1_task("bai-2")])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_count"] == 3 and body["imported"] == 2
    assert body["skipped"][0]["task_id"] == "bai-1"
    _assert_counts_match(site, body)


def test_zip_v1_duplicate_yaml_id_counts_once(site):
    task = {k: v for k, v in _v1_task("bai-trung").items() if k not in ("files", "tests")}
    entries = _v1_zip_entries("folder-a", task) + _v1_zip_entries("folder-b", task)
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["task_ids"] == ["bai-trung"]
    assert body["skipped"] and "bai-trung" in body["skipped"][0]["reason"]
    _assert_counts_match(site, body)


def test_zip_v1_yaml_id_is_canonical_not_folder_name(site):
    task = {k: v for k, v in _v1_task("bai-that").items() if k not in ("files", "tests")}
    response = _post_zip(site, _v1_zip_entries("ten-thu-muc-khac", task))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-that"]
    _assert_counts_match(site, body)


def test_zip_tb_and_v1_id_collision_counts_once(site):
    task = {k: v for k, v in _v1_task("tb-hello").items() if k not in ("files", "tests")}
    entries = _tb_entries("tb-hello") + _v1_zip_entries("v1-folder", task)
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["task_ids"] == ["tb-hello"]
    assert body["skipped"]
    _assert_counts_match(site, body)


def test_md_duplicate_section_id_counts_once(site):
    md = "## bai-1\n\nDe bai mot.\n\n## bai-1\n\nDe bai trung id.\n\n## bai-2\n\nDe bai hai.\n"
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("bo.md", md, "text/markdown")})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_count"] == 3 and body["imported"] == 2
    _assert_counts_match(site, body)


def test_swe_duplicate_instance_id_counts_once(site, tmp_path):
    repo, sha = _make_checkout(tmp_path)
    instance = _swe_instance(sha)
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe.json", json.dumps([instance, instance]), "application/json")},
        data={"repo_checkout": str(repo)})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_count"] == 2 and body["imported"] == 1
    _assert_counts_match(site, body)


# --------------------------------------------------------------- thiếu trục
def test_json_v1_missing_axis_is_skipped_without_leftover(site):
    no_axis = _v1_task("bai-thieu-truc")
    del no_axis["axis"]
    bad_axis = _v1_task("bai-sai-truc", axis="Trục lạ")
    response = _post_json(site, [no_axis, bad_axis, _v1_task("bai-good")])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-good"]
    reasons = {row["task_id"]: row["reason"] for row in body["skipped"]}
    assert "axis" in reasons["bai-thieu-truc"]
    assert "axis" in reasons["bai-sai-truc"]
    assert _disk_task_ids(site["path"]) == ["bai-good"]  # không để lại thư mục hỏng
    _assert_counts_match(site, body)


def test_zip_v1_missing_axis_is_skipped_without_leftover(site):
    task = {k: v for k, v in _v1_task("bai-thieu-truc").items()
            if k not in ("files", "tests", "axis")}
    entries = _v1_zip_entries("bai-thieu-truc", task) + _tb_entries("tb-good")
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["tb-good"]
    assert "axis" in body["skipped"][0]["reason"]
    assert _disk_task_ids(site["path"]) == ["tb-good"]
    _assert_counts_match(site, body)


# ---------------------------------------------------------------- file lớn
def test_upload_over_cap_is_413(site, monkeypatch):
    monkeypatch.setattr(bench_api, "MAX_UPLOAD_BYTES", 256)
    response = _post_json(site, [_v1_task("bai-1")])
    assert response.status_code == 413
    assert _disk_task_ids(site["path"]) == []


def test_zip_bomb_total_size_is_refused(site, monkeypatch):
    monkeypatch.setattr(bench_api, "MAX_ZIP_TOTAL_BYTES", 1024 * 1024)
    entries = _tb_entries("tb-hello")
    entries.append(("tb-hello/big.bin", b"\0" * (2 * 1024 * 1024)))
    response = _post_zip(site, entries)
    assert response.status_code == 400, response.text
    assert "lớn" in response.json()["detail"]
    assert _disk_task_ids(site["path"]) == []


def test_zip_too_many_members_is_refused(site, monkeypatch):
    monkeypatch.setattr(bench_api, "MAX_ZIP_MEMBERS", 3)
    response = _post_zip(site, _tb_entries("tb-hello"))
    assert response.status_code == 400, response.text
    assert _disk_task_ids(site["path"]) == []


def test_zip_member_over_cap_is_refused(site, monkeypatch):
    monkeypatch.setattr(bench_api, "MAX_ZIP_MEMBER_BYTES", 1024)
    entries = _tb_entries("tb-hello")
    entries.append(("tb-hello/tests/big.py", b"x" * 4096))
    response = _post_zip(site, entries)
    assert response.status_code == 400, response.text
    assert "big.py" in response.json()["detail"]
    assert _disk_task_ids(site["path"]) == []


# ------------------------------------------------------- không nạp nửa vời
def test_swe_unappliable_patch_leaves_no_dest_and_retry_works(tmp_path):
    repo, sha = _make_checkout(tmp_path)
    bad = _swe_instance(sha, test_patch="this is not a patch\n")
    result = bi.import_swebench(bad, tmp_path / "out",
                                timeouts={"agent": 600, "test": 300}, repo_checkout=repo)
    assert result.skipped and "test_patch" in result.reason
    assert not (tmp_path / "out" / "sample__calc-1").exists()
    good = _swe_instance(sha)
    retry = bi.import_swebench(good, tmp_path / "out",
                               timeouts={"agent": 600, "test": 300}, repo_checkout=repo)
    assert retry.ok, retry.reason


def test_tb_copy_failure_skips_and_leaves_no_dest(tmp_path, monkeypatch):
    src = tmp_path / "tb-src"
    shutil.copytree(FIXTURES / "tb-hello", src)
    real_copy = shutil.copyfile
    calls = {"n": 0}

    def flaky_copy(a, b, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full (gia lap)")
        return real_copy(a, b, **kwargs)

    monkeypatch.setattr(bi.shutil, "copyfile", flaky_copy)
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.skipped and "disk full" in result.reason
    assert not (tmp_path / "out" / "tb-src").exists()


def test_v1_write_collision_leaves_no_half_task(site):
    task = _v1_task("bai-va-cham", files={"a": "file", "a/b.py": "nested"})
    response = _post_json(site, [task, _v1_task("bai-good")])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-good"]
    assert _disk_task_ids(site["path"]) == ["bai-good"]
    _assert_counts_match(site, body)


def test_zip_task_nested_deep_is_imported_not_ignored(site):
    entries = [(f"nhom/phu/{name}", data) for name, data in _tb_entries("tb-deep")]
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["tb-deep"]
    _assert_counts_match(site, body)


def test_corrupt_task_yaml_on_disk_does_not_500_the_set_list(site):
    bad = site["path"] / "bench-tasks" / "bai-hong"
    bad.mkdir(parents=True)
    (bad / "task.yaml").write_text("id: [chua dong\n", encoding="utf-8")
    response = _post_json(site, [_v1_task("bai-good")])
    assert response.status_code == 201, response.text
    sets = _sets(site["client"])
    assert sets[response.json()["id"]]["task_count_loaded"] == 1
    assert sets["kite"]["task_count_loaded"] == 24  # bai-hong không được đếm là chạy được
