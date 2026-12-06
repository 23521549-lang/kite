"""Trang Kiến thức: hành trình qua API thật + RAG + duyệt bài học.

Phạm vi kiểm theo ĐÚNG backend/FE có trong worktree này (``main`` @ ``b488932``):

* API Kiến thức: ``POST /api/knowledge`` (1 file / request), ``GET /api/knowledge``,
  ``GET /api/knowledge/{doc_id}``, ``GET /api/knowledge/{doc_id}/markdown``,
  ``DELETE /api/knowledge/{doc_id}``, ``POST /api/knowledge/{doc_id}/reconvert``.
  Nạp nhiều file = N request, mỗi request tạo 1 tài liệu ``.md`` riêng.
* RAG: ``knowledge_index.search`` (SQLite FTS5) tự đồng bộ theo ``converted.md`` trên
  đĩa — sửa file rồi tìm lại là thấy nội dung mới (re-chunk/re-embed), xóa là mất.
* Bài học chờ duyệt sống ở hàng đợi ``memory`` của repo
  (``POST /api/repos/memory/{entry_id}/approve|reject``), KHÔNG ở kho Kiến thức:
  chưa duyệt thì không vào RAG, duyệt rồi mới thành bài học của repo — và vẫn
  không vào chỉ mục Kiến thức (hai kho khác nhau).

Hai test ``test_tree_*``/``test_edit_*`` cuối file từng ghi lại bằng máy những gì
bản mô tả trang (cây thư mục gốc "kite" -> 2 thư mục Kiến thức/Bài học, sửa file
ngay trên trang) ĐÒI mà backend CHƯA có. Từ wave 2, router
``web/knowledge_api.py`` ĐÃ có thật (cây ``<state>/kite`` + SQLite của
``knowledge_store``), nên hai test đó nay khẳng định hành vi mới thay vì pin
lỗi cũ. Router chưa mount vào ``create_app`` (việc của wave tích hợp) nên hai
test này mount router trên app FastAPI riêng, như ``test_knowledge_tree_api.py``.

Mọi test dùng SQLite + thư mục tạm (``tmp_path``), không đụng DB thật/demo, chạy
lại được từ đầu.
"""

from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("markitdown")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from poc.kaggle_worker import knowledge_index as ki  # noqa: E402
from poc.kaggle_worker import memory  # noqa: E402
from poc.kaggle_worker.web import knowledge as know  # noqa: E402
from poc.kaggle_worker.web import knowledge_api as kapi  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import (FakeGateway, FakeOps, NOW, PASSWORD, SECRET,  # noqa: E402
                                             signed_in)


@pytest.fixture
def page_site(tmp_path):
    """Một site web đầy đủ trên thư mục tạm (y hệt fixture ``site`` của gói 6)."""
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway = FakeOps(), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "path": tmp_path, "clock": clock}


def _upload(client, headers, filename, body, **data):
    return client.post("/api/knowledge", files={"file": (filename, body, "text/markdown")},
                       data={"scope": "global", **data}, headers=headers)


# ---------------------------------------------------------------- nạp nhiều file
def test_upload_three_markdown_files_creates_three_docs(page_site):
    headers = signed_in(page_site)
    client = page_site["client"]
    bodies = {"huong-dan.md": "# Hướng dẫn\n\nDùng pytest -q cho repo này.\n",
              "trien-khai.md": "# Triển khai\n\nMáy chạy Docker Compose, sao lưu EBS hằng ngày.\n",
              "nau-an.md": "# Nấu ăn\n\nPhở bò cần quế, hồi và gừng nướng.\n"}
    doc_ids = []
    for filename, body in bodies.items():
        resp = _upload(client, headers, filename, body.encode())
        assert resp.status_code == 201, resp.text
        meta = resp.json()
        assert meta["filename"] == filename and meta["status"] == "ready"
        assert meta["converter"] == "passthrough" and meta["scope"] == "global"
        doc_ids.append(meta["doc_id"])
    assert len(set(doc_ids)) == 3, "mỗi file nạp lên phải là một tài liệu riêng"
    docs = client.get("/api/knowledge", headers=headers).json()["documents"]
    assert {d["filename"] for d in docs} == set(bodies)
    for doc_id, (filename, body) in zip(doc_ids, bodies.items()):
        got = client.get(f"/api/knowledge/{doc_id}", headers=headers)
        assert got.status_code == 200 and got.json()["filename"] == filename
        md = client.get(f"/api/knowledge/{doc_id}/markdown", headers=headers)
        assert md.status_code == 200 and md.text == body


def test_read_unknown_doc_is_404(page_site):
    headers = signed_in(page_site)
    client = page_site["client"]
    missing = "a" * 32
    assert client.get(f"/api/knowledge/{missing}", headers=headers).status_code == 404
    assert client.get(f"/api/knowledge/{missing}/markdown", headers=headers).status_code == 404
    assert client.delete(f"/api/knowledge/{missing}", headers=headers).status_code == 404


def test_list_filters_by_scope_and_tag(page_site):
    headers = signed_in(page_site)
    client = page_site["client"]
    _upload(client, headers, "chung.md", b"# c\n", tags="docs")
    # scope 'environment' phải trỏ vào môi trường có thật: id ma bị 404
    # (tài liệu mồ côi không trang nào hiện được), id thật thì 201.
    ghost = client.post("/api/knowledge",
                        files={"file": ("ma.md", b"# m\n", "text/markdown")},
                        data={"scope": "environment", "environment_id": "env-ma",
                              "tags": "docs"},
                        headers=headers)
    assert ghost.status_code == 404, ghost.text
    env_id = str(page_site["store"].add_repo("envrepo", "/tmp/envrepo", ""))
    env = client.post("/api/knowledge",
                      files={"file": ("rieng.md", b"# r\n", "text/markdown")},
                      data={"scope": "environment", "environment_id": env_id, "tags": "docs"},
                      headers=headers)
    assert env.status_code == 201, env.text
    assert len(client.get("/api/knowledge", headers=headers).json()["documents"]) == 2
    assert len(client.get("/api/knowledge", params={"scope": "environment"},
                          headers=headers).json()["documents"]) == 1
    assert len(client.get("/api/knowledge", params={"tag": "docs"},
                          headers=headers).json()["documents"]) == 2
    assert client.get("/api/knowledge", params={"tag": "khong-co"},
                      headers=headers).json()["documents"] == []


def test_upload_rejects_bad_format_and_oversize(page_site):
    headers = signed_in(page_site)
    client = page_site["client"]
    bad = client.post("/api/knowledge",
                      files={"file": ("chuong-trinh.exe", b"MZ" + b"x" * 10, "application/octet-stream")},
                      data={"scope": "global"}, headers=headers)
    assert bad.status_code == 400 and "không được nhận" in bad.json()["error"]
    big = client.post("/api/knowledge",
                      files={"file": ("lon.txt", b"x" * (know.MAX_FILE_BYTES + 1), "text/plain")},
                      data={"scope": "global"}, headers=headers)
    assert big.status_code == 413, big.text[:200]
    assert client.get("/api/knowledge", headers=headers).json()["documents"] == []


def test_delete_doc_removes_it_from_list_and_search(page_site):
    headers = signed_in(page_site)
    client = page_site["client"]
    state = page_site["path"]
    doc_id = _upload(client, headers, "xoa.md",
                     "# Xoá\n\nTừ khoá duy nhất zanzibar trong tài liệu này.\n".encode()).json()["doc_id"]
    assert ki.search(state, "zanzibar")[0]["doc_id"] == doc_id
    resp = client.delete(f"/api/knowledge/{doc_id}", headers=headers)
    assert resp.status_code == 200 and resp.json() == {"ok": True, "doc_id": doc_id}
    assert client.get("/api/knowledge", headers=headers).json()["documents"] == []
    assert ki.search(state, "zanzibar") == []
    assert not (state / "knowledge" / doc_id).exists()


def test_knowledge_endpoints_require_login(page_site):
    client = page_site["client"]
    assert client.get("/api/knowledge").status_code == 401
    assert client.post("/api/knowledge",
                       files={"file": ("a.md", b"x", "text/markdown")}).status_code == 401
    assert client.get("/api/knowledge/" + "a" * 32).status_code == 401
    assert client.delete("/api/knowledge/" + "a" * 32).status_code == 401


# ---------------------------------------------------------------- bài học chờ duyệt
def test_pending_lesson_is_not_in_rag_until_approved(page_site):
    headers = signed_in(page_site)
    client = page_site["client"]
    state, repo = page_site["path"], page_site["path"] / "repo"
    repo.mkdir()
    # Bài học đề xuất mang từ khoá duy nhất "quokka": chưa duyệt thì RAG không thấy.
    entry = memory.propose_lesson(state, repo, "chat",
                                  "Bài học quokka: đừng sửa file test khi chưa chạy pytest")
    assert [e["id"] for e in memory.list_pending(state)] == [entry["id"]]
    assert memory.lessons(state, repo) == []
    assert ki.search(state, "quokka") == []
    # Duyệt qua đúng endpoint web: thành bài học của repo...
    resp = client.post(f"/api/repos/memory/{entry['id']}/approve", headers=headers)
    assert resp.status_code == 200 and resp.json()["approved"] is True, resp.text
    assert memory.list_pending(state) == []
    assert any("quokka" in line for line in memory.lessons(state, repo))
    # ...nhưng vẫn KHÔNG vào chỉ mục Kiến thức: bài học và tài liệu là hai kho khác nhau.
    assert ki.search(state, "quokka") == []
    # Từ chối: bài học thứ hai không bao giờ thành bài học, cũng không vào RAG.
    other = memory.propose_lesson(state, repo, "chat",
                                  "Bài học wombat: đừng commit file .env")
    resp = client.post(f"/api/repos/memory/{other['id']}/reject", headers=headers)
    assert resp.status_code == 200 and resp.json()["approved"] is False, resp.text
    assert memory.list_pending(state) == [] and memory.lessons(state, repo) == [
        line for line in memory.lessons(state, repo) if "wombat" not in line]
    assert ki.search(state, "wombat") == []


def test_memory_approve_rejects_bad_and_unknown_ids(page_site):
    headers = signed_in(page_site)
    client = page_site["client"]
    assert client.post("/api/repos/memory/khong-phai-id/approve", headers=headers).status_code == 400
    assert client.post("/api/repos/memory/" + "f" * 8 + "/approve", headers=headers).status_code == 404
    assert client.post("/api/repos/memory/" + "f" * 8 + "/reject", headers=headers).status_code == 404


# ---------------------------------------------------------------- sửa file -> re-chunk/re-embed
def test_editing_converted_markdown_rechunks_and_reembeds(tmp_path):
    """Không có endpoint sửa: sửa là ghi đè ``converted.md`` trên đĩa, chỉ mục tự
    đọc lại ở lần tìm sau (sig = mtime + cỡ file)."""
    doc_id = know.ingest_document(
        tmp_path, "bench.md",
        "# Bench\n\n34 bài polyglot. So sánh ghép cặp bằng McNemar chính xác.\n".encode())["doc_id"]
    assert ki.search(tmp_path, "McNemar")[0]["doc_id"] == doc_id
    converted = tmp_path / "knowledge" / doc_id / "converted.md"
    converted.write_text("# Bench\n\nTừ nay dùng khoảng Clopper-Pearson.\n", encoding="utf-8")
    os.utime(converted, ns=(converted.stat().st_mtime_ns + 10**9,) * 2)
    assert ki.search(tmp_path, "McNemar") == []
    hits = ki.search(tmp_path, "Clopper")
    assert len(hits) == 1 and hits[0]["doc_id"] == doc_id and hits[0]["filename"] == "bench.md"
    assert ki.rebuild(tmp_path)["documents"] == 1
    assert ki.search(tmp_path, "Clopper")[0]["doc_id"] == doc_id


def test_search_scopes_follow_the_document(tmp_path):
    know.ingest_document(tmp_path, "deploy.md",
                         "# Triển khai\n\nMật khẩu web đổi ở trang Cài đặt, cần mã 2FA.\n".encode())
    know.ingest_document(tmp_path, "bench.md",
                         "# Bench\n\nSo sánh ghép cặp bằng McNemar chính xác.\n".encode(),
                         "environment", "env-1")
    assert ki.search(tmp_path, "McNemar", scope="global") == []
    assert ki.search(tmp_path, "McNemar", environment_id="env-1")[0]["filename"] == "bench.md"
    assert ki.search(tmp_path, "mat khau 2FA")[0]["filename"] == "deploy.md"  # gõ không dấu vẫn thấy


# ---------------------------------------------------------------- cây thư mục + sửa file (router đã có thật)
def _tree_site(tmp_path):
    """Router cây kiến thức mount trên app FastAPI riêng (chưa mount vào create_app)."""
    state_dir = tmp_path / "tree-state"
    state_dir.mkdir()
    engine = connect(sqlite_url(tmp_path / "tree.sqlite3"))

    def auth(request):
        return SimpleNamespace(username="han")

    def audit(session, action, target="", ok=True, detail=None):
        pass

    app = FastAPI()
    app.include_router(kapi.create_router(SimpleNamespace(state_dir=state_dir, engine=engine),
                                         auth, audit))
    return TestClient(app, raise_server_exceptions=False), state_dir


def test_tree_endpoint_returns_kite_root_with_two_branches(tmp_path):
    """Khoảng trống cũ đã lấp: GET /api/knowledge-tree trả cây gốc "kite" ->
    2 nhánh Kiến thức/Bài học; nạp file xong cây hiện file dưới chủ đề."""
    client, _state = _tree_site(tmp_path)
    tree = client.get("/api/knowledge-tree")
    assert tree.status_code == 200, tree.text
    body = tree.json()
    assert body["name"] == "kite"
    assert [b["name"] for b in body["children"]] == ["Kiến thức theo chủ đề", "Bài học theo repo"]
    assert all(b["children"] == [] for b in body["children"])
    assert body["note"] == "chưa có dữ liệu thật"
    resp = client.post("/api/knowledge-tree/upload",
                       files=[("files", ("huong-dan.md",
                                         "# Hướng dẫn\n\nDùng pytest -q cho repo này.\n",
                                         "text/markdown"))])
    assert resp.status_code == 201, resp.text
    written = resp.json()["results"][0]["files"]
    assert written == ["Kiến thức/huong-dan/huong-dan.md"]
    tree = client.get("/api/knowledge-tree").json()
    assert tree["children"][0]["children"][0]["name"] == "huong-dan"
    assert tree["children"][0]["children"][0]["children"][0]["path"] == written[0]
    assert "note" not in tree  # đã có dữ liệu thật thì không còn ghi chú "chưa có"


def test_edit_endpoint_updates_file_and_search(tmp_path):
    """Khoảng trống cũ đã lấp: PUT /api/knowledge-tree/files/<rel> sửa nội
    dung file ngay trên trang; tìm lại thấy nội dung mới, không thấy nội dung cũ."""
    client, _state = _tree_site(tmp_path)
    client.post("/api/knowledge-tree/upload",
                files=[("files", ("sua.md", "# Cũ\n\nTừ khoá duy nhất quokka-sua.\n",
                                  "text/markdown"))])
    rel = client.get("/api/knowledge-tree").json()["children"][0]["children"][0]["children"][0]["path"]
    assert rel == "Kiến thức/cu/cu.md"
    assert "quokka-sua" in client.get(f"/api/knowledge-tree/files/{rel}").text
    saved = client.put(f"/api/knowledge-tree/files/{rel}",
                       json={"content": "# Mới\n\nTừ nay dùng khoảng wombat-moi.\n"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["ok"] is True and saved.json()["path"] == rel
    assert client.get(f"/api/knowledge-tree/files/{rel}").text.startswith("# Mới")
    found = client.get("/api/knowledge-tree/search", params={"q": "wombat-moi"}).json()
    assert [r["file"] for r in found["results"]] == [rel]
    gone = client.get("/api/knowledge-tree/search", params={"q": "quokka-sua"}).json()
    assert gone["results"] == []
