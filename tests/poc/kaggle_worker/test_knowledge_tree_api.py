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
import re
import time
import zipfile

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("markitdown")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text as sql_text  # noqa: E402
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


def _tree_file_paths(node):
    """Every file path in a tree response, flattened (the page's file count)."""
    paths = [node["path"]] if node.get("kind") == "file" else []
    for child in node.get("children") or []:
        paths.extend(_tree_file_paths(child))
    return paths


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


def test_pending_file_on_disk_listed_in_pending_not_tree_then_approved_into_tree(site):
    # A lesson file placed on disk by hand: sync_tree registers it pending.
    # It must NOT appear in the approved-only tree, must appear in the
    # pending tab's `files` (not silently vanish), stay out of RAG, and be
    # approvable through the file endpoint into the tree.
    rel = "Bài học/repo-x/bai-dat-tay.md"
    target = site["state_dir"] / "kite" / rel
    target.parent.mkdir(parents=True)
    target.write_text("# Bài đặt tay\n\nNội dung đặt tay zebra-tay-dat.\n", encoding="utf-8")
    tree = site["client"].get("/api/knowledge-tree").json()
    assert _tree_file_paths(tree) == []
    assert tree["children"][1]["children"] == []
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
    assert pending["lessons"] == []
    assert [f["rel_path"] for f in pending["files"]] == [rel]
    pending_file = pending["files"][0]
    assert pending_file["approval_status"] == "pending"
    assert pending_file["tier"] == "lesson" and pending_file["repo"] == "repo-x"
    assert pending_file["name"] == "bai-dat-tay.md"
    assert "zebra-tay-dat" in pending_file["text"]
    # RAG gate intact while pending: no chunks, no search hit.
    assert site["client"].get("/api/knowledge-tree/chunks").json()["chunks"] == []
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-tay-dat"}).json()["results"] == []
    # Approve through the file endpoint: it joins the tree and the chunks.
    approved = site["client"].post(f"/api/knowledge-tree/files/{rel}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["file"]["approval_status"] == "approved"
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == [rel]
    assert site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"] == []
    chunks = site["client"].get("/api/knowledge-tree/chunks",
                                params={"file": rel}).json()["chunks"]
    assert chunks and all(c["approval"] == "approved" for c in chunks)
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-tay-dat"}).json()["results"]


def test_pending_file_rejected_via_file_endpoint_hidden_from_both_tabs(site):
    rel = "Bài học/repo-x/bai-se-tu-choi.md"
    target = site["state_dir"] / "kite" / rel
    target.parent.mkdir(parents=True)
    target.write_text("# Bài sẽ từ chối\n\nNội dung zebra-tu-choi.\n", encoding="utf-8")
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
    assert [f["rel_path"] for f in pending["files"]] == [rel]
    rejected = site["client"].post(f"/api/knowledge-tree/files/{rel}/reject")
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["file"]["approval_status"] == "rejected"
    # Rejected: in neither tab, and never in RAG.
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == []
    assert site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"] == []
    assert site["client"].get("/api/knowledge-tree/chunks").json()["chunks"] == []


def test_tree_counts_only_approved_files(site, tmp_path):
    # 3 approved knowledge files (upload) + 1 approved lesson, minus 1
    # rejected knowledge file, plus 1 pending lesson file on disk and 1
    # queued lesson: the tree must hold exactly the 3 approved-and-valid
    # files, so every count the page derives from it counts approved only.
    site["client"].post("/api/knowledge-tree/upload",
                        files=[("files", ("huong-dan.md", MD_DOC, "text/markdown"))])
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bài học đã duyệt đếm vào cây")
    lesson_rel = site["client"].post(
        f"/api/knowledge-tree/lessons/{entry['id']}/approve").json()["file"]
    _propose(site, repo, "Bài học còn chờ trong hàng đợi")
    pending_rel = "Bài học/repo-x/bai-cho-tren-dia.md"
    target = site["state_dir"] / "kite" / pending_rel
    target.parent.mkdir(parents=True)
    target.write_text("# Bài chờ trên đĩa\n\nChưa duyệt.\n", encoding="utf-8")
    rejected_rel = "Kiến thức/huong-dan-trien-khai/cai-at.md"
    assert site["client"].post(
        f"/api/knowledge-tree/files/{rejected_rel}/reject").status_code == 200
    tree = site["client"].get("/api/knowledge-tree").json()
    paths = _tree_file_paths(tree)
    assert len(paths) == 3
    assert lesson_rel in paths
    assert rejected_rel not in paths and pending_rel not in paths
    # Per-branch counts agree: 2 knowledge files + 1 lesson file.
    assert len(_tree_file_paths(tree["children"][0])) == 2
    assert len(_tree_file_paths(tree["children"][1])) == 1
    # The pending tab holds the rest: 1 queued lesson + 1 pending file,
    # and the rejected file is in neither tab.
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
    assert len(pending["lessons"]) == 1
    assert [f["rel_path"] for f in pending["files"]] == [pending_rel]


def test_edit_pending_lesson_then_approve_writes_edited_text(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bản gốc chưa sửa zebra-goc")
    edited = site["client"].put(f"/api/knowledge-tree/lessons/{entry['id']}",
                                json={"text": "Bản đã sửa zebra-sua rồi mới duyệt"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["lesson"]["text"] == "Bản đã sửa zebra-sua rồi mới duyệt"
    assert ("knowledge_lesson_edit", entry["id"], True) in site["audit"]
    # The saved draft is what the pending tab now lists; still no file/chunks.
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
    assert [e["text"] for e in pending["lessons"]] == ["Bản đã sửa zebra-sua rồi mới duyệt"]
    assert site["client"].get("/api/knowledge-tree/chunks").json()["chunks"] == []
    # Approving writes the EDITED text to the tree file and memory, not the original.
    report = site["client"].post(f"/api/knowledge-tree/lessons/{entry['id']}/approve").json()
    file_text = (site["state_dir"] / "kite" / report["file"]).read_text(encoding="utf-8")
    assert "zebra-sua" in file_text and "zebra-goc" not in file_text
    assert report["text"] == "Bản đã sửa zebra-sua rồi mới duyệt"
    memory_text = (site["state_dir"] / "memory"
                   / f"{memory.repo_key(repo)}.md").read_text(encoding="utf-8")
    assert "zebra-sua" in memory_text and "zebra-goc" not in memory_text
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-sua"}).json()["results"]
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-goc"}).json()["results"] == []


def test_approve_with_text_body_writes_edited_text_in_one_call(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bản gốc một bước zebra-goc-mot")
    resp = site["client"].post(f"/api/knowledge-tree/lessons/{entry['id']}/approve",
                               json={"text": "Duyệt kèm bản sửa zebra-mot-buoc"})
    assert resp.status_code == 200, resp.text
    report = resp.json()
    file_text = (site["state_dir"] / "kite" / report["file"]).read_text(encoding="utf-8")
    assert "zebra-mot-buoc" in file_text and "zebra-goc-mot" not in file_text
    assert site["client"].get("/api/knowledge-tree/lessons/pending").json()["lessons"] == []
    # Approving without a body still approves the queued text (page compat).
    entry2 = _propose(site, repo, "Bài duyệt không kèm body zebra-thuong")
    resp2 = site["client"].post(f"/api/knowledge-tree/lessons/{entry2['id']}/approve")
    assert resp2.status_code == 200, resp2.text
    assert "zebra-thuong" in (site["state_dir"] / "kite" / resp2.json()["file"]).read_text(
        encoding="utf-8")


def test_edit_pending_lesson_validation(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bài để kiểm tra sửa")
    base = "/api/knowledge-tree/lessons"
    assert site["client"].put(f"{base}/khong-co-id-nay",
                              json={"text": "x"}).status_code == 404
    assert site["client"].put(f"{base}/{entry['id']}",
                              json={"text": "   "}).status_code == 400
    assert site["client"].put(f"{base}/{entry['id']}",
                              json={"text": 123}).status_code == 400
    assert site["client"].put(f"{base}/{entry['id']}", json={}).status_code == 400
    assert site["client"].post(f"{base}/{entry['id']}/approve",
                               json={"text": ""}).status_code == 400
    # Failed edits leave the queued text untouched and the entry pending.
    pending = site["client"].get(f"{base}/pending").json()
    assert [e["text"] for e in pending["lessons"]] == ["Bài để kiểm tra sửa"]
    # A non-lesson queue entry (preference) cannot be edited as a lesson.
    preference = memory.propose_preference(site["state_dir"], "Trả lời ngắn gọn")
    assert site["client"].put(f"{base}/{preference['id']}",
                              json={"text": "sửa lén"}).status_code == 404
    assert [e["text"] for e in memory.list_pending(site["state_dir"])
            if e["id"] == preference["id"]] == ["Trả lời ngắn gọn"]
    # Editing an already-approved entry is a 404 (it left the queue).
    assert site["client"].post(f"{base}/{entry['id']}/approve").status_code == 200
    assert site["client"].put(f"{base}/{entry['id']}",
                              json={"text": "sửa muộn"}).status_code == 404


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


# ------------------------------------------------------------------ fold / pending groups / dedup / expiry / embed gate

def test_fold_handles_d_and_case():
    # NFKD + đ→d, cả BE lẫn FE đều có (FE: foldSearch trong KnowledgePending.ts).
    # NFKD alone leaves đ intact — it is its own letter, not d + a mark.
    assert kapi._fold("Đổi mật khẩu") == "doi mat khau"
    assert kapi._fold("MẬT KHẨU") == "mat khau"
    assert kapi._fold("không dấu") == "khong dau"
    assert kapi._fold("") == ""


def test_pending_groups_by_repo(site, tmp_path):
    repo_a, repo_b = str(tmp_path / "repo-a"), str(tmp_path / "repo-b")
    first = _propose(site, repo_a, "Bài một repo a")
    second = _propose(site, repo_a, "Bài hai repo a")
    third = _propose(site, repo_b, "Bài một repo b")
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
    assert [e["id"] for e in pending["lessons"]] == [first["id"], second["id"], third["id"]]
    groups = pending["groups"]
    assert [(g["repo"], [e["id"] for e in g["lessons"]]) for g in groups] == [
        (repo_a, [first["id"], second["id"]]), (repo_b, [third["id"]])]
    assert all(g["repo_key"] == memory.repo_key(g["repo"]) for g in groups)
    # Approving moves the entry out of its group and into the tree.
    assert site["client"].post(f"/api/knowledge-tree/lessons/{first['id']}/approve").status_code == 200
    groups = site["client"].get("/api/knowledge-tree/lessons/pending").json()["groups"]
    assert [(g["repo"], len(g["lessons"])) for g in groups] == [(repo_a, 1), (repo_b, 1)]
    tree = site["client"].get("/api/knowledge-tree").json()
    assert tree["children"][1]["children"]  # Bài học branch now has the approved file


def _approve_two_near_duplicate_lessons(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    text_a = ("Luôn chạy test trước khi báo xong và ghi lại kết quả đầy đủ "
              "cho mọi người cùng xem xét kỹ lưỡng")
    text_b = ("Luôn chạy test trước khi báo xong và ghi lại kết quả đầy đủ "
              "cho mọi người cùng xem xét cẩn thận")
    entry_a = _propose(site, repo, text_a)
    entry_b = _propose(site, repo, text_b)
    for entry in (entry_a, entry_b):
        assert site["client"].post(
            f"/api/knowledge-tree/lessons/{entry['id']}/approve").status_code == 200
    return repo, entry_a, entry_b


def test_duplicates_and_merge_keeps_tombstone(site, tmp_path):
    repo, entry_a, entry_b = _approve_two_near_duplicate_lessons(site, tmp_path)
    dups = site["client"].get("/api/knowledge-tree/lessons/duplicates").json()
    assert dups["threshold"] == ks.DUPLICATE_SIMILARITY == 0.8
    assert len(dups["duplicates"]) == 1
    pair = dups["duplicates"][0]
    assert pair["similarity"] >= 0.8
    # The repo filter takes the store repo key (folder name under Bài học).
    assert site["client"].get("/api/knowledge-tree/lessons/duplicates",
                              params={"repo": memory.repo_key(repo)}).json()["duplicates"]
    assert site["client"].get("/api/knowledge-tree/lessons/duplicates",
                              params={"repo": "repo-khac"}).json()["duplicates"] == []
    source_id, target_id = pair["source_id"], pair["target_id"]
    source_path, target_path = pair["source_path"], pair["target_path"]
    # Validation: unknown ids 404, same id / bad body 400.
    assert site["client"].post("/api/knowledge-tree/lessons/merge",
                               json={"source_id": 999999, "target_id": target_id}).status_code == 404
    assert site["client"].post("/api/knowledge-tree/lessons/merge",
                               json={"source_id": source_id, "target_id": source_id}).status_code == 400
    assert site["client"].post("/api/knowledge-tree/lessons/merge",
                               json={"source_id": "x"}).status_code == 400
    resp = site["client"].post("/api/knowledge-tree/lessons/merge",
                               json={"source_id": source_id, "target_id": target_id})
    assert resp.status_code == 200, resp.text
    assert resp.json()["target"]["rel_path"] == target_path
    assert ("knowledge_lesson_merge", str(target_id), True) in site["audit"]
    merged_text = site["client"].get(f"/api/knowledge-tree/files/{target_path}").text
    assert "Gộp từ " + source_path in merged_text
    assert not (site["state_dir"] / "kite" / source_path).exists()
    # Tombstone: the source row survives (inactive, merged_into target) and a
    # tree sync does not delete it; it is gone from the tree and the chunks.
    tomb = site["store"].get_file(source_id)
    assert tomb is not None and tomb["active"] is False and tomb["merged_into"] == target_id
    site["client"].get("/api/knowledge-tree")  # sync_tree runs on tree reads
    assert site["store"].get_file(source_id)["merged_into"] == target_id
    assert all(f["rel_path"] != source_path for f in site["store"].list_files())
    assert all(c["file"] != source_path
               for c in site["client"].get("/api/knowledge-tree/chunks").json()["chunks"])
    assert site["client"].get("/api/knowledge-tree/lessons/duplicates").json()["duplicates"] == []


# ------------------------------------------- k1-fix: cổng merge/TTL/duplicates qua HTTP
def test_merge_gate_blocks_unapproved_both_ends(site, tmp_path):
    # L1 (k1-review, CAO): merge bắt cả hai đầu đã duyệt còn hiệu lực.
    repo = str(tmp_path / "repo-a")
    entry_a = _propose(site, repo, "Bài duyệt đích zebra-dich")
    entry_b = _propose(site, repo, "Bài duyệt nguồn zebra-nguon")
    entry_c = _propose(site, repo, "Bài sẽ bị từ chối zebra-tu-choi")
    rels = {}
    for entry in (entry_a, entry_b, entry_c):
        rels[entry["id"]] = site["client"].post(
            f"/api/knowledge-tree/lessons/{entry['id']}/approve").json()["file"]
    assert site["client"].post(
        f"/api/knowledge-tree/files/{rels[entry_c['id']]}/reject").status_code == 200
    # A pending lesson file placed on disk by hand.
    pending_rel = f"Bài học/{memory.repo_key(repo)}/cho-duyet.md"
    target = site["state_dir"] / "kite" / pending_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# Chờ duyệt\n\nzebra-cho-chua-duyet\n", encoding="utf-8")
    pending_files = site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"]
    pending_id = next(f["id"] for f in pending_files if f["rel_path"] == pending_rel)
    id_a = site["store"].get_file(rel_path=rels[entry_a["id"]])["id"]
    id_b = site["store"].get_file(rel_path=rels[entry_b["id"]])["id"]
    id_c = site["store"].get_file(rel_path=rels[entry_c["id"]])["id"]

    def merge(source_id, target_id):
        return site["client"].post("/api/knowledge-tree/lessons/merge",
                                   json={"source_id": source_id, "target_id": target_id})

    # pending -> approved: 400, unapproved content stays out of tree + RAG.
    resp = merge(pending_id, id_a)
    assert resp.status_code == 400 and "chờ duyệt" in resp.json()["detail"]
    assert "zebra-cho-chua-duyet" not in site["client"].get(
        f"/api/knowledge-tree/files/{rels[entry_a['id']]}").text
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-cho-chua-duyet"}).json()["results"] == []
    # rejected -> approved: 400, rejected content stays out of RAG.
    resp = merge(id_c, id_b)
    assert resp.status_code == 400 and "từ chối" in resp.json()["detail"]
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-tu-choi"}).json()["results"] == []
    # approved -> pending: 400, the approved lesson does not vanish.
    resp = merge(id_a, pending_id)
    assert resp.status_code == 400 and "bài đích" in resp.json()["detail"]
    assert rels[entry_a["id"]] in _tree_file_paths(site["client"].get("/api/knowledge-tree").json())
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-dich"}).json()["results"]
    # approved + approved still merges.
    resp = merge(id_b, id_a)
    assert resp.status_code == 200, resp.text
    merged_text = site["client"].get(f"/api/knowledge-tree/files/{rels[entry_a['id']]}").text
    assert "zebra-nguon" in merged_text and "zebra-dich" in merged_text
    assert rels[entry_b["id"]] not in _tree_file_paths(
        site["client"].get("/api/knowledge-tree").json())


def test_merge_binary_approved_lesson_400_clean_message(site, tmp_path):
    # Vệ sinh thông điệp: bài học nhị phân đã duyệt (file .md không phải
    # văn bản UTF-8, index bỏ qua với 0 chunk nhưng vẫn duyệt được) khi gộp
    # phải trả 400 với câu tiếng Việt rõ ràng — không dump lỗi codec thô
    # (UnicodeDecodeError là ValueError nên trước đây lọt nguyên văn qua
    # cổng ValueError → 400 của route merge).
    repo = str(tmp_path / "repo-a")
    key = memory.repo_key(repo)
    root = site["state_dir"] / "kite"
    good_rel = f"Bài học/{key}/bai-tot.md"
    bad_rel = f"Bài học/{key}/bai-nhi-phan.md"
    (root / good_rel).parent.mkdir(parents=True, exist_ok=True)
    (root / good_rel).write_text("# Bài tốt\n\nNội dung zebra-tot.\n", encoding="utf-8")
    (root / bad_rel).write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x80\x81binary-garbage\x00\x01")
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"]
    ids = {f["rel_path"]: f["id"] for f in pending}
    for rel in (good_rel, bad_rel):
        assert site["client"].post(
            f"/api/knowledge-tree/files/{rel}/approve").status_code == 200

    def merge(source_id, target_id):
        return site["client"].post("/api/knowledge-tree/lessons/merge",
                                   json={"source_id": source_id, "target_id": target_id})

    for source_id, target_id, role in ((ids[bad_rel], ids[good_rel], "nguồn"),
                                       (ids[good_rel], ids[bad_rel], "đích")):
        resp = merge(source_id, target_id)
        assert resp.status_code == 400, resp.text
        detail = resp.json()["detail"]
        assert "không đọc được dạng văn bản" in detail and role in detail
        lowered = detail.lower()
        assert "codec" not in lowered and "unicodedecodeerror" not in lowered
        assert "position" not in lowered and not re.search(r"byte 0x[0-9a-f]+", lowered)
    # Gộp thất bại không chạm đĩa/DB: cả hai file + hàng còn nguyên.
    assert (root / good_rel).read_text(encoding="utf-8") == "# Bài tốt\n\nNội dung zebra-tot.\n"
    assert (root / bad_rel).is_file()
    for rel in (good_rel, bad_rel):
        row = site["store"].get_file(ids[rel])
        assert row["active"] is True and row["merged_into"] is None


def test_merge_missing_lesson_file_400_clean_message(site, tmp_path):
    # Cùng điểm đọc với bài nhị phân: file bài học đã duyệt bị mất trên đĩa
    # (hàng DB còn, chưa có lượt sync nào gỡ) thì merge trả 400 sạch —
    # không 500 và không dump lỗi hệ điều hành thô.
    repo = str(tmp_path / "repo-a")
    key = memory.repo_key(repo)
    root = site["state_dir"] / "kite"
    source_rel = f"Bài học/{key}/bai-nguon.md"
    target_rel = f"Bài học/{key}/bai-dich.md"
    (root / source_rel).parent.mkdir(parents=True, exist_ok=True)
    (root / source_rel).write_text("# Nguồn\n\nNội dung zebra-nguon.\n", encoding="utf-8")
    (root / target_rel).write_text("# Đích\n\nNội dung zebra-dich.\n", encoding="utf-8")
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"]
    ids = {f["rel_path"]: f["id"] for f in pending}
    for rel in (source_rel, target_rel):
        assert site["client"].post(
            f"/api/knowledge-tree/files/{rel}/approve").status_code == 200
    (root / source_rel).unlink()
    resp = site["client"].post("/api/knowledge-tree/lessons/merge",
                               json={"source_id": ids[source_rel],
                                     "target_id": ids[target_rel]})
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "không đọc được trên đĩa" in detail and "nguồn" in detail
    lowered = detail.lower()
    assert "errno" not in lowered and "no such file" not in lowered
    assert (root / target_rel).read_text(encoding="utf-8") == "# Đích\n\nNội dung zebra-dich.\n"
    row = site["store"].get_file(ids[source_rel])
    assert row["active"] is True and row["merged_into"] is None


def test_edit_over_ttl_lesson_does_not_revive_until_reapproved(site, tmp_path):
    # L2 + đường duyệt lại: sửa file quá TTL không tự gia hạn; file hiện ở
    # tab Chờ duyệt với cờ expired; duyệt lại mới về cây.
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bài TTL zebra-ttl-goc")
    rel = site["client"].post(f"/api/knowledge-tree/lessons/{entry['id']}/approve").json()["file"]
    old = time.time() - (ks.LESSON_TTL_DAYS + 1) * 86400
    with site["store"].engine.begin() as conn:
        conn.execute(sql_text("UPDATE knowledge_files SET approved_at = :t WHERE rel_path = :r"),
                     {"t": old, "r": rel})
    saved = site["client"].put(f"/api/knowledge-tree/files/{rel}",
                               json={"content": "# Đã sửa\n\nzebra-ttl-da-sua\n"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["file"]["approved_at"] == pytest.approx(old)
    # Still out of tree + RAG after the edit.
    assert rel not in _tree_file_paths(site["client"].get("/api/knowledge-tree").json())
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-ttl-da-sua"}).json()["results"] == []
    assert site["client"].get("/api/knowledge-tree/chunks",
                              params={"file": rel}).json()["chunks"] == []
    # Listed in the pending tab as expired, carrying the edited text.
    pending_files = site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"]
    expired_entry = next(f for f in pending_files if f["rel_path"] == rel)
    assert expired_entry["expired"] is True and expired_entry["approval_status"] == "expired"
    assert "zebra-ttl-da-sua" in expired_entry["text"]
    # Re-approval stamps a fresh approved_at and the edited text enters RAG.
    revived = site["client"].post(f"/api/knowledge-tree/files/{rel}/approve")
    assert revived.status_code == 200, revived.text
    assert revived.json()["file"]["approved_at"] > old
    assert rel in _tree_file_paths(site["client"].get("/api/knowledge-tree").json())
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-ttl-da-sua"}).json()["results"]


def test_duplicates_ignore_pending_verbatim_copy(site, tmp_path):
    # L3: a pending verbatim copy of an approved lesson forms no pair.
    repo, entry_a, _entry_b = _approve_two_near_duplicate_lessons(site, tmp_path)
    pairs_before = site["client"].get("/api/knowledge-tree/lessons/duplicates").json()["duplicates"]
    assert len(pairs_before) == 1
    approved_rel = pairs_before[0]["source_path"]
    approved_text = site["client"].get(f"/api/knowledge-tree/files/{approved_rel}").text
    copy_rel = f"Bài học/{memory.repo_key(repo)}/ban-sao-cho.md"
    target = site["state_dir"] / "kite" / copy_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(approved_text, encoding="utf-8")
    pending_files = site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"]
    copy_id = next(f["id"] for f in pending_files if f["rel_path"] == copy_rel)
    pairs = site["client"].get("/api/knowledge-tree/lessons/duplicates").json()["duplicates"]
    assert pairs == pairs_before
    assert all(copy_id not in (p["source_id"], p["target_id"]) for p in pairs)


def test_first_load_parallel_tree_and_pending_sync_race(site, tmp_path):
    # Hồi quy race k1-test-e2e ở đúng cặp hàm endpoint trang gọi song song
    # ở lượt tải đầu (Promise.all): list_tree + list_pending_files cùng
    # sync_tree trên file chưa đăng ký → trước đây UNIQUE rel_path → 500 →
    # tab Chờ duyệt rỗng giả. Nay 8 luồng đồng thời → 0 lỗi, đủ dữ liệu.
    import threading

    docs = {
        "Kiến thức/huong-dan/huong-dan.md": "# Hướng dẫn\n\nNội dung.\n",
        "Kiến thức/trien-khai/trien-khai.md": "# Triển khai\n\nNội dung.\n",
        "Bài học/repo-x/bai-dat-tay.md": "# Bài đặt tay\n\nzebra-race-dat-tay\n",
    }
    for rel, text in docs.items():
        target = site["state_dir"] / "kite" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    errors: list[str] = []
    barrier = threading.Barrier(8)

    def call(fn, name):
        barrier.wait()
        try:
            fn(site["state_dir"], site["store"])
        except Exception as exc:  # noqa: BLE001 - test đếm mọi lỗi
            errors.append(f"{name}: {type(exc).__name__}: {exc}")

    threads = []
    for i in range(4):
        threads.append(threading.Thread(target=call, args=(kapi.list_tree, f"tree-{i}")))
        threads.append(threading.Thread(target=call, args=(kapi.list_pending_files, f"pending-{i}")))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    tree = site["client"].get("/api/knowledge-tree").json()
    assert sorted(_tree_file_paths(tree)) == sorted(
        rel for rel in docs if rel.startswith("Kiến thức"))
    pending_files = site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"]
    assert [f["rel_path"] for f in pending_files] == ["Bài học/repo-x/bai-dat-tay.md"]
    assert "zebra-race-dat-tay" in pending_files[0]["text"]


def test_expire_stale_lesson_180_days(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bài học sẽ hết hạn sau nửa năm")
    resp = site["client"].post(f"/api/knowledge-tree/lessons/{entry['id']}/approve")
    rel = resp.json()["file"]
    # Backdate the APPROVAL 181 days: past the 180-day TTL (the TTL anchor
    # is approved_at, not the last edit).
    old = time.time() - (ks.LESSON_TTL_DAYS + 1) * 86400
    with site["store"].engine.begin() as conn:
        conn.execute(sql_text("UPDATE knowledge_files SET approved_at = :t WHERE rel_path = :r"),
                     {"t": old, "r": rel})
    # The RAG gate already holds before /expire runs: no chunks, no search hit,
    # not embeddable — and the approved-only tree already hides the over-TTL
    # lesson (approved but no longer valid). The pending tab DOES list it,
    # flagged expired, so the owner can re-approve it from there.
    assert site["client"].get("/api/knowledge-tree/chunks", params={"file": rel}).json()["chunks"] == []
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "hết hạn sau nửa năm"}).json()["results"] == []
    assert site["client"].get("/api/knowledge-tree/embeddable").json()["files"] == []
    tree = site["client"].get("/api/knowledge-tree").json()
    assert rel not in _tree_file_paths(tree)
    assert tree["children"][1]["children"] == []
    pending_files = site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"]
    assert [f["rel_path"] for f in pending_files] == [rel]
    assert pending_files[0]["expired"] is True
    assert pending_files[0]["approval_status"] == "expired"
    assert "hết hạn sau nửa năm" in pending_files[0]["text"]
    assert site["client"].get("/api/knowledge-tree/lessons").json()["repos"] == []
    expired = site["client"].post("/api/knowledge-tree/lessons/expire")
    assert expired.status_code == 200, expired.text
    assert [e["rel_path"] for e in expired.json()["expired"]] == [rel]
    assert expired.json()["count"] == 1
    assert ("knowledge_lesson_expire", "", True) in site["audit"]
    # Second call expires nothing (idempotent).
    assert site["client"].post("/api/knowledge-tree/lessons/expire").json()["count"] == 0
    assert site["store"].get_file(rel_path=rel)["approval_status"] == "expired"
    # Expired: out of the tree, but listed in the pending tab (expired flag)
    # awaiting re-approval — it does not vanish without a trace.
    tree = site["client"].get("/api/knowledge-tree").json()
    assert rel not in _tree_file_paths(tree)
    assert tree["children"][1]["children"] == []
    pending_files = site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"]
    assert [f["rel_path"] for f in pending_files] == [rel]
    assert pending_files[0]["expired"] is True
    # Re-approving the file brings it back to life (in the tree, embeddable
    # again) with a fresh approved_at, and it leaves the pending tab.
    revived = site["client"].post(f"/api/knowledge-tree/files/{rel}/approve")
    assert revived.status_code == 200, revived.text
    assert revived.json()["file"]["approval_status"] == "approved"
    assert revived.json()["file"]["approved_at"] > old
    assert site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"] == []
    assert rel in _tree_file_paths(site["client"].get("/api/knowledge-tree").json())
    assert [f["rel_path"]
            for f in site["client"].get("/api/knowledge-tree/embeddable").json()["files"]] == [rel]


def test_embed_gate_only_approved(site, tmp_path):
    site["client"].post("/api/knowledge-tree/upload",
                        files=[("files", ("huong-dan.md", MD_DOC, "text/markdown"))])
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bài học chờ duyệt không được embed")
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
    assert [e["id"] for e in pending["lessons"]] == [entry["id"]]
    # Pending has no file and no chunks; the embeddable list holds only the
    # approved upload, never the pending lesson.
    chunks = site["client"].get("/api/knowledge-tree/chunks").json()["chunks"]
    assert chunks and all(c["approval"] == "approved" for c in chunks)
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "chờ duyệt"}).json()["results"] == []
    embeddable = site["client"].get("/api/knowledge-tree/embeddable").json()
    assert len(embeddable["files"]) == 3
    assert all(f["approval_status"] == "approved" for f in embeddable["files"])
    # Mark one file embedded: it leaves the list, stays searchable.
    rel = embeddable["files"][0]["rel_path"]
    marked = site["client"].post(f"/api/knowledge-tree/files/{rel}/mark-embedded")
    assert marked.status_code == 200, marked.text
    assert marked.json()["file"]["embedding_status"] == "embedded"
    remaining = [f["rel_path"]
                 for f in site["client"].get("/api/knowledge-tree/embeddable").json()["files"]]
    assert rel not in remaining and len(remaining) == 2
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "triển khai"}).json()["results"]
    # A failed embed also leaves the list (it is not retried as not_embedded).
    rel2 = remaining[0]
    failed = site["client"].post(f"/api/knowledge-tree/files/{rel2}/mark-embedding-failed")
    assert failed.status_code == 200
    assert failed.json()["file"]["embedding_status"] == "failed"
    assert [f["rel_path"]
            for f in site["client"].get("/api/knowledge-tree/embeddable").json()["files"]] == [remaining[1]]
    # Marking an unknown file is a 404; a bad rel path is a 400.
    assert site["client"].post(
        "/api/knowledge-tree/files/Kiến thức/khong-co/x.md/mark-embedded").status_code == 404
    assert site["client"].post(
        "/api/knowledge-tree/files/Kiến thức/x.txt/mark-embedded").status_code == 400


def test_file_reject_removes_from_rag(site):
    site["client"].post("/api/knowledge-tree/upload",
                        files=[("files", ("huong-dan.md", MD_DOC, "text/markdown"))])
    rel = "Kiến thức/huong-dan-trien-khai/cai-at.md"  # slugify drops "đ" (ascii-only)
    rejected = site["client"].post(f"/api/knowledge-tree/files/{rel}/reject")
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["file"]["approval_status"] == "rejected"
    assert site["client"].get("/api/knowledge-tree/chunks", params={"file": rel}).json()["chunks"] == []
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "Cài đặt Python"}).json()["results"] == []
    assert rel not in [f["rel_path"]
                       for f in site["client"].get("/api/knowledge-tree/embeddable").json()["files"]]
    # Rejected leaves the approved-only tree too (2 of the 3 upload files
    # remain) and does not resurface in the pending tab.
    paths = _tree_file_paths(site["client"].get("/api/knowledge-tree").json())
    assert rel not in paths and len(paths) == 2
    assert site["client"].get("/api/knowledge-tree/lessons/pending").json()["files"] == []
    # Unknown file 404, bad rel path 400 (same validation as the other file routes).
    assert site["client"].post(
        "/api/knowledge-tree/files/Kiến thức/khong-co/x.md/approve").status_code == 404
    assert site["client"].post(
        "/api/knowledge-tree/files/Kiến thức/x.txt/approve").status_code == 400


# ------------------------------------------------------------------ 2tab coverage (lane k1-test-unit)

def test_lessons_list_applies_validity_gate_mixed_repos(site, tmp_path):
    repo_a, repo_b = str(tmp_path / "repo-a"), str(tmp_path / "repo-b")
    keep = _propose(site, repo_a, "Bài còn hiệu lực zebra-keep")
    stale = _propose(site, repo_a, "Bài quá hạn cùng repo zebra-stale")
    stale_b = _propose(site, repo_b, "Bài quá hạn repo khác zebra-stale-b")
    rels = {}
    for entry in (keep, stale, stale_b):
        rels[entry["id"]] = site["client"].post(
            f"/api/knowledge-tree/lessons/{entry['id']}/approve").json()["file"]
    old = time.time() - (ks.LESSON_TTL_DAYS + 1) * 86400
    with site["store"].engine.begin() as conn:
        for entry in (stale, stale_b):
            conn.execute(sql_text("UPDATE knowledge_files SET approved_at = :t WHERE rel_path = :r"),
                         {"t": old, "r": rels[entry["id"]]})
    # A queued lesson and a pending disk file never count as approved lessons.
    _propose(site, repo_a, "Bài còn chờ zebra-queued")
    disk_rel = "Bài học/repo-x/bai-cho.md"
    target = site["state_dir"] / "kite" / disk_rel
    target.parent.mkdir(parents=True)
    target.write_text("# Bài chờ\n\nzebra-disk\n", encoding="utf-8")
    site["client"].get("/api/knowledge-tree/lessons/pending")  # sync registers the disk file
    # Before /expire runs: only the still-valid lesson is listed; repo-b,
    # whose only lesson is over TTL, disappears entirely.
    repos = site["client"].get("/api/knowledge-tree/lessons").json()["repos"]
    assert [r["repo"] for r in repos] == [memory.repo_key(repo_a)]
    assert repos[0]["files"] == [rels[keep["id"]]]
    assert "zebra-keep" in repos[0]["lessons"][0]
    assert all("zebra-stale" not in text and "zebra-queued" not in text
               and "zebra-disk" not in text
               for r in repos for text in r["lessons"])
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == [rels[keep["id"]]]
    # Rejecting the last valid lesson file empties the list (with the note).
    assert site["client"].post(
        f"/api/knowledge-tree/files/{rels[keep['id']]}/reject").status_code == 200
    empty = site["client"].get("/api/knowledge-tree/lessons").json()
    assert empty["repos"] == [] and empty["note"] == "chưa có dữ liệu thật"
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == []


def test_knowledge_docs_never_expire_in_tree(site):
    site["client"].post("/api/knowledge-tree/upload",
                        files=[("files", ("huong-dan.md", MD_DOC, "text/markdown"))])
    ancient = time.time() - 1000 * 86400
    with site["store"].engine.begin() as conn:
        conn.execute(sql_text("UPDATE knowledge_files SET updated_at = :t"), {"t": ancient})
    # TTL applies to lessons only: 1000-day-old knowledge docs stay in the
    # tree and stay embeddable.
    assert len(_tree_file_paths(site["client"].get("/api/knowledge-tree").json())) == 3
    assert len(site["client"].get("/api/knowledge-tree/embeddable").json()["files"]) == 3


def test_pending_pill_count_is_lessons_plus_files(site, tmp_path):
    def pending_count():
        pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
        return pending, len(pending["lessons"]) + len(pending["files"])

    pending, count = pending_count()
    assert count == 0 and pending["note"] == "chưa có dữ liệu thật"
    repo = str(tmp_path / "repo-a")
    lesson1 = _propose(site, repo, "Bài chờ một")
    lesson2 = _propose(site, repo, "Bài chờ hai")
    file_rels = []
    for name in ("bai-a.md", "bai-b.md"):
        rel = f"Bài học/repo-x/{name}"
        target = site["state_dir"] / "kite" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# {name}\n\nNội dung {name} zebra-{name}.\n", encoding="utf-8")
        file_rels.append(rel)
    pending, count = pending_count()
    assert count == 4 and "note" not in pending
    assert [f["rel_path"] for f in pending["files"]] == file_rels  # rel_path order
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == []
    # Approving one pending file: pending 4 -> 3, tree 0 -> 1, and the file
    # now counts as an approved lesson of its repo.
    assert site["client"].post(
        f"/api/knowledge-tree/files/{file_rels[0]}/approve").status_code == 200
    pending, count = pending_count()
    assert count == 3 and [f["rel_path"] for f in pending["files"]] == [file_rels[1]]
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == [file_rels[0]]
    repos = site["client"].get("/api/knowledge-tree/lessons").json()["repos"]
    assert [(r["repo"], r["files"]) for r in repos] == [("repo-x", [file_rels[0]])]
    # Rejecting a queued lesson and the other pending file drains the count.
    assert site["client"].post(
        f"/api/knowledge-tree/lessons/{lesson1['id']}/reject").status_code == 200
    assert pending_count()[1] == 2
    assert site["client"].post(
        f"/api/knowledge-tree/files/{file_rels[1]}/reject").status_code == 200
    assert pending_count()[1] == 1
    # Approving the last queued lesson empties the pending tab (note returns).
    assert site["client"].post(
        f"/api/knowledge-tree/lessons/{lesson2['id']}/approve").status_code == 200
    pending, count = pending_count()
    assert count == 0 and pending["note"] == "chưa có dữ liệu thật"
    assert len(_tree_file_paths(site["client"].get("/api/knowledge-tree").json())) == 2


def test_pending_tab_empty_states_across_last_item_transitions(site, tmp_path):
    # Edge lifecycle of the two tabs, counted at every step: empty store ->
    # approve the last pending lesson -> reject the last pending lesson ->
    # reject the only pending file. Each time the pending tab drains it
    # must return its exact empty state (all three lists empty + the
    # no-data note the page keys its empty message on).
    client = site["client"]

    def snapshot():
        tree = client.get("/api/knowledge-tree").json()
        pending = client.get("/api/knowledge-tree/lessons/pending").json()
        lessons = client.get("/api/knowledge-tree/lessons").json()
        return tree, pending, lessons

    def assert_pending_empty(pending):
        assert pending["lessons"] == [] and pending["groups"] == []
        assert pending["files"] == [] and pending["note"] == "chưa có dữ liệu thật"

    # 1. Empty store: 0 files, 0 pending — both tabs empty, no error.
    tree, pending, lessons = snapshot()
    assert _tree_file_paths(tree) == []
    assert [b["children"] for b in tree["children"]] == [[], []]
    assert tree["note"] == "chưa có dữ liệu thật"
    assert_pending_empty(pending)
    assert lessons["repos"] == [] and lessons["note"] == "chưa có dữ liệu thật"
    assert site["store"].list_files() == []

    # 2. Approve the last (only) pending lesson: the pending tab drains to
    # its empty state and the tree gains exactly that one file.
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bài chờ duy nhất zebra-cuoi")
    tree, pending, lessons = snapshot()
    assert len(pending["lessons"]) == 1 and len(pending["groups"]) == 1
    assert pending["files"] == [] and "note" not in pending
    assert _tree_file_paths(tree) == []
    approved = client.post(f"/api/knowledge-tree/lessons/{entry['id']}/approve")
    assert approved.status_code == 200, approved.text
    rel = approved.json()["file"]
    tree, pending, lessons = snapshot()
    assert_pending_empty(pending)
    assert _tree_file_paths(tree) == [rel]
    assert [r["files"] for r in lessons["repos"]] == [[rel]]

    # 3. Reject the last pending lesson: the pending tab drains again and
    # the approved file stays alone in the tree.
    entry2 = _propose(site, repo, "Bài chờ sẽ từ chối zebra-tu-choi-cuoi")
    assert len(client.get("/api/knowledge-tree/lessons/pending").json()["lessons"]) == 1
    rejected = client.post(f"/api/knowledge-tree/lessons/{entry2['id']}/reject")
    assert rejected.status_code == 200 and rejected.json()["approved"] is False
    tree, pending, lessons = snapshot()
    assert_pending_empty(pending)
    assert _tree_file_paths(tree) == [rel]
    assert [r["files"] for r in lessons["repos"]] == [[rel]]

    # 4. The only pending file is rejected: it disappears from both tabs
    # (never in the tree, gone from pending) and RAG never sees it.
    file_rel = "Bài học/repo-x/bai-cho-duy-nhat.md"
    target = site["state_dir"] / "kite" / file_rel
    target.parent.mkdir(parents=True)
    target.write_text("# Bài chờ duy nhất\n\nNội dung zebra-file-cuoi.\n", encoding="utf-8")
    tree, pending, lessons = snapshot()
    assert [f["rel_path"] for f in pending["files"]] == [file_rel]
    assert pending["lessons"] == [] and "note" not in pending
    assert _tree_file_paths(tree) == [rel]
    assert client.get("/api/knowledge-tree/search",
                      params={"q": "zebra-file-cuoi"}).json()["results"] == []
    rejected_file = client.post(f"/api/knowledge-tree/files/{file_rel}/reject")
    assert rejected_file.status_code == 200, rejected_file.text
    assert rejected_file.json()["file"]["approval_status"] == "rejected"
    tree, pending, lessons = snapshot()
    assert_pending_empty(pending)
    assert _tree_file_paths(tree) == [rel]
    assert [r["files"] for r in lessons["repos"]] == [[rel]]
    assert client.get("/api/knowledge-tree/chunks",
                      params={"file": file_rel}).json()["chunks"] == []
    assert client.get("/api/knowledge-tree/search",
                      params={"q": "zebra-file-cuoi"}).json()["results"] == []


def test_edit_pending_lesson_rejects_file_ids(site):
    rel = "Bài học/repo-x/bai-dat-tay.md"
    target = site["state_dir"] / "kite" / rel
    target.parent.mkdir(parents=True)
    target.write_text("# Bài đặt tay\n\nNội dung gốc zebra-file-id.\n", encoding="utf-8")
    pending = site["client"].get("/api/knowledge-tree/lessons/pending").json()
    file_row = pending["files"][0]
    base = "/api/knowledge-tree/lessons"
    # The lessons endpoints address queued entries only: a pending FILE's
    # store id (or its file name) is not a lesson entry id.
    for bogus_id in (str(file_row["id"]), "bai-dat-tay.md", "bai-dat-tay"):
        assert site["client"].put(f"{base}/{bogus_id}",
                                  json={"text": "sửa lén"}).status_code == 404
        assert site["client"].post(f"{base}/{bogus_id}/approve",
                                   json={"text": "duyệt lén"}).status_code == 404
        assert site["client"].post(f"{base}/{bogus_id}/approve").status_code == 404
    # The file is untouched: still pending with its original text, no lesson queued.
    pending = site["client"].get(f"{base}/pending").json()
    assert pending["lessons"] == []
    assert [f["rel_path"] for f in pending["files"]] == [rel]
    assert "zebra-file-id" in pending["files"][0]["text"]
    assert "sửa lén" not in pending["files"][0]["text"]
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == []


def test_approve_with_invalid_text_keeps_entry_pending(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bản gốc zebra-invalid")
    base = "/api/knowledge-tree/lessons"
    for bad in ({"text": "   "}, {"text": 123}, {"text": None}):
        assert site["client"].post(f"{base}/{entry['id']}/approve",
                                   json=bad).status_code == 400
    # Nothing was approved or written; the queued text is intact.
    pending = site["client"].get(f"{base}/pending").json()
    assert [e["text"] for e in pending["lessons"]] == ["Bản gốc zebra-invalid"]
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == []
    assert site["client"].get(base).json()["repos"] == []
    # An unknown id with a valid edited text is still a 404, as is approving
    # a non-lesson entry (preference) with an edited text.
    assert site["client"].post(f"{base}/khong-co-id/approve",
                               json={"text": "bản sửa"}).status_code == 404
    preference = memory.propose_preference(site["state_dir"], "Trả lời ngắn gọn")
    assert site["client"].post(f"{base}/{preference['id']}/approve",
                               json={"text": "sửa lén"}).status_code == 404
    assert [e["text"] for e in memory.list_pending(site["state_dir"])
            if e["id"] == preference["id"]] == ["Trả lời ngắn gọn"]
    # An empty JSON object carries no edited text: the queued text is approved.
    resp = site["client"].post(f"{base}/{entry['id']}/approve", json={})
    assert resp.status_code == 200, resp.text
    assert "zebra-invalid" in (site["state_dir"] / "kite" / resp.json()["file"]).read_text(
        encoding="utf-8")


def test_approve_rejects_present_but_invalid_bodies(site, tmp_path):
    # Approve is as strict as PUT: a body that is present but broken JSON or
    # not a JSON object is a 400 and approves nothing (it used to fall back
    # to approving the queued text). No body approves the queued text; a
    # valid {"text"} approves the edited draft.
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bản gốc zebra-body")
    base = "/api/knowledge-tree/lessons"
    url = f"{base}/{entry['id']}/approve"
    bad_calls = [
        {"content": b"{khong phai json", "headers": {"Content-Type": "application/json"}},
        {"content": b"   ", "headers": {"Content-Type": "application/json"}},
        {"content": b"\xff\xfe{", "headers": {"Content-Type": "application/json"}},
        {"json": ["text"]},
        {"json": "text"},
        {"json": 123},
        # Literal JSON null: json=None would mean "no body" to the client.
        {"content": b"null", "headers": {"Content-Type": "application/json"}},
        {"json": True},
    ]
    for kwargs in bad_calls:
        assert site["client"].post(url, **kwargs).status_code == 400, kwargs
    # Nothing was approved or written; the queued text is intact.
    pending = site["client"].get(f"{base}/pending").json()
    assert [e["text"] for e in pending["lessons"]] == ["Bản gốc zebra-body"]
    assert _tree_file_paths(site["client"].get("/api/knowledge-tree").json()) == []
    assert site["store"].list_files() == []
    # A valid {"text"} approves the edited draft in one call.
    resp = site["client"].post(url, json={"text": "Bản sửa zebra-body-sua"})
    assert resp.status_code == 200, resp.text
    file_text = (site["state_dir"] / "kite" / resp.json()["file"]).read_text(encoding="utf-8")
    assert "zebra-body-sua" in file_text and "Bản gốc" not in file_text
    # No body at all approves the queued text, as before.
    entry2 = _propose(site, repo, "Bài duyệt không body zebra-khong-body")
    resp2 = site["client"].post(f"{base}/{entry2['id']}/approve")
    assert resp2.status_code == 200, resp2.text
    assert "zebra-khong-body" in (site["state_dir"] / "kite" / resp2.json()["file"]).read_text(
        encoding="utf-8")
    assert site["client"].get(f"{base}/pending").json()["lessons"] == []


def test_edit_pending_lesson_normalizes_and_rejects_bad_bodies(site, tmp_path):
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bản gốc")
    base = "/api/knowledge-tree/lessons"
    edited = site["client"].put(f"{base}/{entry['id']}",
                                json={"text": "  Dòng một\n\n  Dòng   hai\tba  "})
    assert edited.status_code == 200, edited.text
    assert edited.json()["lesson"]["text"] == "Dòng một Dòng hai ba"
    pending = site["client"].get(f"{base}/pending").json()
    assert [e["text"] for e in pending["groups"][0]["lessons"]] == ["Dòng một Dòng hai ba"]
    # Over-long drafts are capped exactly like propose_lesson (LINE_CHARS).
    long_text = " ".join(["tu"] * 300)
    edited = site["client"].put(f"{base}/{entry['id']}", json={"text": long_text})
    assert edited.status_code == 200, edited.text
    assert edited.json()["lesson"]["text"] == long_text[:memory.LINE_CHARS]
    assert len(edited.json()["lesson"]["text"]) == memory.LINE_CHARS == 400
    # Non-JSON and non-object bodies are 400 and change nothing.
    assert site["client"].put(f"{base}/{entry['id']}", content=b"{khong phai json",
                              headers={"Content-Type": "application/json"}).status_code == 400
    assert site["client"].put(f"{base}/{entry['id']}", json=["text"]).status_code == 400
    assert site["client"].put(f"{base}/{entry['id']}", json="text").status_code == 400
    pending = site["client"].get(f"{base}/pending").json()
    assert pending["lessons"][0]["text"] == long_text[:memory.LINE_CHARS]
    # Approving writes the capped, normalised draft.
    report = site["client"].post(f"{base}/{entry['id']}/approve").json()
    assert report["text"] == long_text[:memory.LINE_CHARS]


def test_group_pending_by_repo_pure_edges():
    entries = [
        {"id": "b1", "repo": "/b/repo-x", "text": "một"},
        {"id": "g1", "repo": "", "text": "chung"},
        {"id": "a1", "repo": "/a/repo-x", "text": "hai"},
        {"id": "a2", "repo": "/a/repo-x", "text": "ba"},
        {"id": "g2", "text": "thiếu repo"},
    ]
    groups = kapi.group_pending_by_repo(entries)
    # Sorted by the exact repo string; two repos sharing a base name stay
    # separate groups; queue order is kept inside a group; a missing/empty
    # repo forms the global group with repo_key "".
    assert [(g["repo"], [e["id"] for e in g["lessons"]]) for g in groups] == [
        ("", ["g1", "g2"]), ("/a/repo-x", ["a1", "a2"]), ("/b/repo-x", ["b1"])]
    assert groups[0]["repo_key"] == ""
    assert groups[1]["repo_key"] == memory.repo_key("/a/repo-x")
    assert groups[2]["repo_key"] == memory.repo_key("/b/repo-x")
    assert groups[1]["repo_key"] != groups[2]["repo_key"]
    assert kapi.group_pending_by_repo([]) == []


def test_responses_leak_no_secrets(site, tmp_path):
    site["client"].post("/api/knowledge-tree/upload",
                        files=[("files", ("huong-dan.md", MD_DOC, "text/markdown"))])
    repo = str(tmp_path / "repo-a")
    entry = _propose(site, repo, "Bài học kiểm tra rò rỉ")
    bodies = [
        site["client"].get("/api/knowledge-tree").text,
        site["client"].get("/api/knowledge-tree/chunks").text,
        site["client"].get("/api/knowledge-tree/search", params={"q": "triển khai"}).text,
        site["client"].get("/api/knowledge-tree/lessons/pending").text,
        site["client"].get("/api/knowledge-tree/lessons").text,
        site["client"].get("/api/knowledge-tree/embeddable").text,
        site["client"].get("/api/knowledge-tree/lessons/duplicates").text,
    ]
    approve_body = site["client"].post(
        f"/api/knowledge-tree/lessons/{entry['id']}/approve").text
    for body in bodies:
        assert "content_hash" not in body
        assert str(site["state_dir"]) not in body
        # Credential-shaped values only: a plain substring check would false-
        # positive on "task-1" (it contains "sk-") and on ordinary words.
        assert not re.search(r"ghp_[A-Za-z0-9]{20,}", body)
        assert not re.search(r"sk-[A-Za-z0-9]{16,}", body)
        assert not re.search(r'"(?:api_key|password|token)"\s*:', body)
        assert "KITE_WORKER_TOKEN" not in body
    # The approve response is the one place that carries a server path by
    # design (memory_file, for traceability) — but still no credential.
    assert "content_hash" not in approve_body
    assert not re.search(r"ghp_[A-Za-z0-9]{20,}", approve_body)
    assert not re.search(r"sk-[A-Za-z0-9]{16,}", approve_body)
    assert not re.search(r'"(?:api_key|password|token)"\s*:', approve_body)
    assert "KITE_WORKER_TOKEN" not in approve_body



def test_binary_md_in_knowledge_tree_is_skipped_not_chunked(site):
    # A3 observation: a hand-placed binary .md in the Kiến thức tier used to
    # be indexed into garbage chunks (decode errors="replace"), even though
    # reading it through the API was already a clean 400. Indexing must skip
    # it: tree reads stay 200, no chunk/RAG hit comes from it, the valid
    # neighbour still indexes, and it is never offered to an embedder.
    good_rel = "Kiến thức/chu-de/tot.md"
    bad_rel = "Kiến thức/chu-de/nhi-phan.md"
    root = site["state_dir"] / "kite"
    (root / good_rel).parent.mkdir(parents=True)
    (root / good_rel).write_text("# Tốt\n\nNội dung tốt zebra-tot.\n", encoding="utf-8")
    (root / bad_rel).write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe garbage-token-nhi-phan \x80\x00")
    tree = site["client"].get("/api/knowledge-tree")
    assert tree.status_code == 200
    assert sorted(_tree_file_paths(tree.json())) == sorted([good_rel, bad_rel])
    chunks = site["client"].get("/api/knowledge-tree/chunks").json()["chunks"]
    assert chunks and {c["file"] for c in chunks} == {good_rel}
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "garbage-token-nhi-phan"}).json()["results"] == []
    assert site["client"].get("/api/knowledge-tree/search",
                              params={"q": "zebra-tot"}).json()["results"]
    embeddable = site["client"].get("/api/knowledge-tree/embeddable").json()["files"]
    assert [f["rel_path"] for f in embeddable] == [good_rel]
    # Reading the binary file itself stays the clean 400 from before.
    assert site["client"].get(f"/api/knowledge-tree/files/{bad_rel}").status_code == 400
