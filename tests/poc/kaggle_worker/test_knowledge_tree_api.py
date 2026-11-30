"""Lane tích hợp (wave 2) — trang Kiến thức: the knowledge-tree router, rewired.

One source of truth: ``web/knowledge_store.py`` — the tree is ``<state>/kite``
(``Kiến thức/<chủ đề>`` / ``Bài học/<repo>``) with the SQLite index as its
mirror. The old parallel layout (``knowledge-tree/topics|lessons``) and the
old ``chunks.json`` store are gone; these tests pin the store-backed
behaviour instead (including that uploads/approvals actually land in
``knowledge_files``).

The router is mounted on a bare FastAPI app here with a fake auth/audit and a
fake context (``state_dir`` + a real SQLite engine), in the style of
test_goi4_workspace.py — ``app.py`` is not edited by this lane, so the mount
itself is covered by the integration wave, not here. Fixtures build documents
in-test (minimal OOXML via zipfile, a hand-written minimal PDF) — no committed
binary files.
"""

from __future__ import annotations

import io
import zipfile

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("markitdown")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from poc.kaggle_worker import memory  # noqa: E402
from poc.kaggle_worker.web import knowledge_api as kapi  # noqa: E402
from poc.kaggle_worker.web import knowledge_store as ks  # noqa: E402
from poc.kaggle_worker.web.db import connect, sqlite_url  # noqa: E402

MD_DOC = """# Hướng dẫn triển khai

Mở đầu chung về triển khai Kite trên máy chủ.

## Cài đặt

Cài đặt Python rồi cài Kite từ mã nguồn, kiểm tra cổng 8000.

## Vận hành

Theo dõi nhật ký và khởi động lại khi cần, giữ bản sao lưu cấu hình.
"""

MD_SINGLE = "# Ghi chú nhanh\n\nChỉ một đoạn duy nhất, không có mục con.\n"


@pytest.fixture
def site(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    auth_calls: list = []
    audit_calls: list = []

    def auth(request):
        auth_calls.append(request.url.path)
        return SimpleNamespace(username="han")

    def audit(session, action, target="", ok=True, detail=None):
        audit_calls.append((action, target, ok))

    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    store = ks.KnowledgeStore(engine)
    app = FastAPI()
    app.include_router(kapi.create_router(SimpleNamespace(state_dir=state_dir, engine=engine),
                                         auth, audit))
    return {"client": TestClient(app, raise_server_exceptions=False),
            "state_dir": state_dir, "audit": audit_calls, "store": store}


def make_docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return buf.getvalue()


def make_blank_pdf() -> bytes:
    # One blank page, no text layer: MarkItDown finds (near-)no text → a scan.
    return (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
            b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
            b"trailer<</Root 1 0 R>>\n%%EOF\n")


# ------------------------------------------------------------------ pure helpers

def test_split_by_heading_sections_and_preamble():
    sections = kapi.split_by_heading(MD_DOC)
    assert [s["heading"] for s in sections] == ["Hướng dẫn triển khai", "Cài đặt", "Vận hành"]
    assert sections[0]["level"] == 1 and sections[1]["level"] == 2
    assert "Mở đầu chung" in sections[0]["text"]
    assert kapi.split_by_heading("") == []
    assert kapi.split_by_heading("chỉ văn bản, không tiêu đề")[0]["heading"] is None


def test_chunking_is_the_store_chunker_headings_h1_h2_max_4000():
    # The router no longer has its own chunker: chunks come from
    # knowledge_store.chunk_markdown (H1–H2 open a chunk, >4000 chars cut at
    # paragraph boundaries). Pin that contract here.
    chunks = ks.chunk_markdown(MD_DOC)
    assert [c.heading for c in chunks] == ["Hướng dẫn triển khai", "Cài đặt", "Vận hành"]
    assert all(len(c.text) <= ks.MAX_CHUNK_CHARS for c in chunks)
    assert ks.MAX_CHUNK_CHARS == 4000


def test_topic_of_first_h1_else_filename():
    assert kapi.topic_of(MD_DOC, "bat-ky-ten-gi.md") == "huong-dan-trien-khai"
    assert kapi.topic_of("không có tiêu đề nào", "Ghi Chú Của Tôi.md") == "ghi-chu-cua-toi"


# ------------------------------------------------------------------ the tree

def test_empty_tree_says_no_real_data(site):
    resp = site["client"].get("/api/knowledge-tree")
    assert resp.status_code == 200
    tree = resp.json()
    assert tree["name"] == "kite"
    assert [b["name"] for b in tree["children"]] == ["Kiến thức theo chủ đề", "Bài học theo repo"]
    assert all(b["children"] == [] for b in tree["children"])
    assert tree["note"] == "chưa có dữ liệu thật"


def test_upload_md_splits_into_many_files_and_chunks(site):
    resp = site["client"].post("/api/knowledge-tree/upload",
                               files=[("files", ("huong-dan.md", MD_DOC, "text/markdown"))])
    assert resp.status_code == 201, resp.text
    result = resp.json()["results"][0]
    assert result["ok"] is True and result["status"] == "ready"
    assert len(result["files"]) == 3
    assert result["files"][0].startswith("Kiến thức/huong-dan-trien-khai/")
    assert all(path.endswith(".md") for path in result["files"])
    assert result["chunks"] == {"files": 3, "chunks": 3}
    # The single source of truth: the files are indexed in knowledge_files.
    assert {f["rel_path"] for f in site["store"].list_files()} == set(result["files"])
    assert all(f["approval_status"] == "approved" for f in site["store"].list_files())
    # The tree now shows the topic branch with three files under it.
    tree = site["client"].get("/api/knowledge-tree").json()
    topics = tree["children"][0]
    assert topics["children"][0]["name"] == "huong-dan-trien-khai"
    assert len(topics["children"][0]["children"]) == 3
    # Chunks carry file/repo/tier/approval metadata, knowledge tier, approved.
    chunks = site["client"].get("/api/knowledge-tree/chunks").json()["chunks"]
    assert chunks and all(c["tier"] == "knowledge" and c["approval"] == "approved" for c in chunks)
    assert all(c["repo"] is None for c in chunks)
    assert {c["file"] for c in chunks} == set(result["files"])


def test_upload_multiple_files_at_once(site):
    resp = site["client"].post(
        "/api/knowledge-tree/upload",
        files=[("files", ("a.md", MD_SINGLE, "text/markdown")),
               ("files", ("b.txt", "Văn bản thuần không tiêu đề.", "text/plain"))])
    assert resp.status_code == 201
    results = resp.json()["results"]
    assert [r["ok"] for r in results] == [True, True]
    assert len(results[0]["files"]) == 1 and len(results[1]["files"]) == 1


def test_upload_docx_goes_through_markitdown(site):
    text = ("Xin chao docx the gioi day la mot doan van ban dai hon nam muoi ky tu "
            "khong trang de qua nguong them noi dung huong dan cai dat")
    resp = site["client"].post("/api/knowledge-tree/upload",
                               files=[("files", ("tai-lieu.docx", make_docx(text),
                                                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document"))])
    assert resp.status_code == 201, resp.text
    result = resp.json()["results"][0]
    assert result["ok"] is True and result["status"] == "ready"
    assert len(result["files"]) == 1  # no headings in the converted text: one file
    content = site["client"].get(f"/api/knowledge-tree/files/{result['files'][0]}").text
    assert "Xin chao docx" in content


def test_upload_scanned_pdf_is_converting_and_splits_nothing(site, monkeypatch):
    # The Docling spawn is best-effort in the router (a missing job module must not
    # fail the upload); force the spawn to a stub so no subprocess is started.
    import poc.kaggle_worker.web.docling_job as dj
    monkeypatch.setattr(dj, "request_reconvert", lambda *a, **k: {"status": "converting"})
    resp = site["client"].post("/api/knowledge-tree/upload",
                               files=[("files", ("quet.pdf", make_blank_pdf(), "application/pdf"))])
    assert resp.status_code == 201, resp.text
    result = resp.json()["results"][0]
    assert result["status"] == "converting" and result["files"] == []
    assert "Docling" in result["note"]
    assert site["client"].get("/api/knowledge-tree").json()["note"] == "chưa có dữ liệu thật"


def test_upload_bad_format_rejected_and_leaves_no_tree(site):
    resp = site["client"].post("/api/knowledge-tree/upload",
                               files=[("files", ("evil.exe", b"MZ" + b"\x00" * 10,
                                                 "application/octet-stream"))])
    assert resp.status_code == 201
    result = resp.json()["results"][0]
    assert result["ok"] is False and result["error"]
    assert not (site["state_dir"] / "kite" / "Kiến thức").exists()
    assert site["store"].list_files() == []


def test_read_and_save_file_rechunks(site):
    site["client"].post("/api/knowledge-tree/upload",
                        files=[("files", ("huong-dan.md", MD_DOC, "text/markdown"))])
    tree = site["client"].get("/api/knowledge-tree").json()
    rel = tree["children"][0]["children"][0]["children"][0]["path"]  # "cai-dat.md" (sorted by name)
    assert "Cài đặt" in site["client"].get(f"/api/knowledge-tree/files/{rel}").text
    new_text = "# Cài đặt\n\nNội dung mới hoàn toàn với từ khóa zebra-quan-trong.\n"
    saved = site["client"].put(f"/api/knowledge-tree/files/{rel}", json={"content": new_text})
    assert saved.status_code == 200, saved.text
    assert saved.json()["chunk_count"] == 1  # the edited file now has one chunk
    assert saved.json()["file"]["approval_status"] == "approved"
    assert site["client"].get(f"/api/knowledge-tree/files/{rel}").text == new_text
    # The store re-chunked the file: the tree still has 3 files, search finds
    # the new wording and no longer finds the old one.
    tree = site["client"].get("/api/knowledge-tree").json()
    assert len(tree["children"][0]["children"][0]["children"]) == 3
    found = site["client"].get("/api/knowledge-tree/search", params={"q": "zebra-quan-trong"}).json()
    assert [r["file"] for r in found["results"]] == [rel]
    assert "vector" in found["retrieval"]  # the endpoint says what retrieval is (and is not)
    gone = site["client"].get("/api/knowledge-tree/search", params={"q": "kiểm tra cổng 8000"}).json()
    assert gone["results"] == [] and gone["note"] == "chưa có dữ liệu thật"


def test_path_traversal_and_unknown_file_refused(site):
    for rel in ("../memory/x.md", "/etc/passwd", "topics/x.txt", "..%2F..%2Fsecret.md",
                "Kiến thức/x.txt", "Khac/chu-de/x.md"):
        assert site["client"].get(f"/api/knowledge-tree/files/{rel}").status_code in (400, 404)
    assert site["client"].put("/api/knowledge-tree/files/Kiến thức/khong-co/nope.md",
                              json={"content": "x"}).status_code == 404
    assert site["client"].put("/api/knowledge-tree/files/Kiến thức/khong-co/x.md",
                              json={"content": 123}).status_code == 400
    assert site["client"].get("/api/knowledge-tree/search").status_code == 400


# ------------------------------------------------------------------ lessons

def _propose(site, repo, text):
    return memory.propose_lesson(site["state_dir"], repo, "task-1", text)


def test_pending_lesson_is_listed_but_never_in_tree_or_chunks(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Luôn chạy test trước khi báo xong")
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
    assert [e["id"] for e in pending["lessons"]] == [entry["id"]]
    assert site["client"].get("/api/knowledge-tree").json()["children"][1]["children"] == []
    assert site["client"].get("/api/knowledge-tree/chunks").json()["chunks"] == []
    assert site["store"].list_files(tier="lesson") == []


def test_approve_lesson_writes_file_and_chunks_it(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Luôn chạy test trước khi báo xong")
    resp = site["client"].post(f"/api/knowledge-tree/lessons/{entry['id']}/approve")
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["approved"] is True
    repo_key = memory.repo_key(repo)
    assert report["file"] == f"Bài học/{repo_key}/{entry['id']}.md"
    # The file is on disk, in the tree, and chunked as an approved lesson.
    assert (site["state_dir"] / "kite" / report["file"]).read_text(
        encoding="utf-8").count("Luôn chạy test") == 1
    row = site["store"].get_file(rel_path=report["file"])
    assert row is not None and row["approval_status"] == "approved" and row["tier"] == "lesson"
    tree = site["client"].get("/api/knowledge-tree").json()
    assert tree["children"][1]["children"]  # Bài học theo repo is no longer empty
    chunks = site["client"].get("/api/knowledge-tree/chunks",
                                params={"file": report["file"]}).json()["chunks"]
    assert chunks and all(c["tier"] == "lesson" and c["approval"] == "approved"
                          and c["repo"] == repo_key for c in chunks)
    # The approved lesson is also listed, grouped by its repo.
    repos = site["client"].get("/api/knowledge-tree/lessons").json()["repos"]
    assert len(repos) == 1 and repos[0]["repo"] == repo_key
    assert "Luôn chạy test" in repos[0]["lessons"][0]
    # Approving the same entry twice is a 404: it is no longer pending.
    assert site["client"].post(f"/api/knowledge-tree/lessons/{entry['id']}/approve").status_code == 404


def test_reject_lesson_drops_it_without_a_file(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bài học sẽ bị từ chối")
    resp = site["client"].post(f"/api/knowledge-tree/lessons/{entry['id']}/reject")
    assert resp.status_code == 200 and resp.json()["approved"] is False
    assert site["client"].get("/api/knowledge-tree/lessons/pending").json()["lessons"] == []
    assert site["client"].get("/api/knowledge-tree/lessons").json()["repos"] == []
    assert not list((site["state_dir"] / "kite").rglob("*.md")) if (
        site["state_dir"] / "kite").exists() else True
    assert site["store"].list_files() == []
    assert site["client"].post(f"/api/knowledge-tree/lessons/{entry['id']}/reject").status_code == 404


def test_search_empty_tree_reports_no_real_data(site):
    resp = site["client"].get("/api/knowledge-tree/search", params={"q": "kite"})
    assert resp.status_code == 200
    assert resp.json()["results"] == [] and resp.json()["note"] == "chưa có dữ liệu thật"


def test_search_is_diacritic_insensitive(site):
    # "tìm kiếm không dấu": gõ không dấu vẫn thấy nội dung có dấu (cùng luật
    # với ô tìm kiếm trên cây của trang).
    site["client"].post("/api/knowledge-tree/upload",
                        files=[("files", ("mat-khau.md",
                                          "# Mật khẩu\n\nĐổi mật khẩu mỗi 90 ngày, không dùng lại mật khẩu cũ.\n",
                                          "text/markdown"))])
    for query in ("mat khau", "MẬT KHẨU", "doi mat khau"):
        found = site["client"].get("/api/knowledge-tree/search", params={"q": query}).json()
        assert found["results"], query
        assert found["results"][0]["file"] == "Kiến thức/mat-khau/mat-khau.md"
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "mat khau khong co"}).json()["results"] == []
