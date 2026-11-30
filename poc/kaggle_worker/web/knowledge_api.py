"""The Knowledge page's back end: a folder tree of Markdown files, on disk.

Single source of truth: ``web/knowledge_store.py``. The tree lives under
``<state>/kite`` with exactly two branches::

    kite/
      Kiến thức/<chủ đề>/...md          # knowledge documents (tier "knowledge")
      Bài học/<repo>/...md              # lessons by repo (tier "lesson")

The SQLite index (``knowledge_files`` / ``knowledge_chunks``) is only an
index of the files on disk — ``KnowledgeStore.sync_tree`` registers new files,
re-chunks changed ones and drops rows whose file is gone. There is NO second
layout (the old ``knowledge-tree/topics|lessons`` layout) and NO second chunk
store (the old ``chunks.json``); both were removed by the wave-2 integration
lane so the page has exactly one tree and one chunk store.

Uploads (``POST /api/knowledge-tree/upload``) still go through the existing
Knowledge store (``web/knowledge.py``: magic-byte check, MarkItDown
conversion, the <50-non-whitespace-char scan rule of ``needs_docling``) and
are then split by heading into many ``.md`` files, one per content section,
under a topic folder named after the document's first H1 (or the file name
when there is no H1). The smallest unit is one ``.md`` file.

Lessons: the source of truth for the pending queue is still ``memory.py``
(``propose_lesson`` / ``list_pending`` / ``approve_pending`` /
``reject_pending``): a pending lesson is only listed and approved/rejected —
it is never written as a file and never chunked. Approving writes the lesson
to ``memory/<repo>.md`` (``memory.approve_pending`` itself) AND as one
``.md`` file under ``Bài học/<repo-key>/<entry_id>.md``, registered in the
store and approved there, so only an approved lesson enters the chunk store.

Chunking + the search store
---------------------------
Chunking is ``knowledge_store.chunk_markdown``: one chunk per H1/H2 heading
(preamble before the first heading is chunk 0), cut at paragraph boundaries
past 4000 characters. Only approved, still-valid content is ever searched or
listed as chunks (``KnowledgeStore.is_embeddable``) — a pending lesson has no
file and no chunks.

RAG retrieval, stated plainly: this repository has NO vector database and NO
embeddings anywhere (``knowledge_index`` is BM25 over SQLite FTS5; a grep for
``embed``/``vector``/``pgvector``/``faiss`` finds nothing but a comment about a
PAT not being embedded in a URL). So the chunk store is a chunk + metadata
store with keyword search (``GET /api/knowledge-tree/search``), NOT a vector
index, and full RAG retrieval with embeddings is DEFERRED by decision of the
owner (Huỳnh Ngọc Thuận) — nothing here pretends an embedding exists. When
that decision changes, the retrieval endpoint is the one place to swap in a
real vector store; the chunk shape (text + file/repo/tier/approval) is already
what an embedder needs.

Mounting (the integration wave adds this to ``web/app.py`` ``create_app``,
before the ``/{path:path}`` catch-all, next to the other ``*_api`` routers —
this module owns no route registration itself, and ``app.py`` is NOT edited
here)::

    from .knowledge_api import create_router as create_knowledge_router
    app.include_router(create_knowledge_router(ctx, auth, audit))

``ctx`` is the ``WebContext`` of ``app.py`` (``ctx.state_dir`` and
``ctx.store.engine`` are used); ``auth`` is its ``auth(request)`` closure
(raises 401/403); ``audit`` is its ``audit(session, action, target, ok,
detail)`` closure. Where there is no real data yet, endpoints say so
(``"chưa có dữ liệu thật"``) instead of inventing content.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse

from .. import memory
from . import knowledge as know
from . import knowledge_store as ks

DIR_KNOWLEDGE = ks.DIR_KNOWLEDGE  # "Kiến thức"
DIR_LESSON = ks.DIR_LESSON        # "Bài học"
NO_DATA_NOTE = "chưa có dữ liệu thật"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_SLUG_BAD = re.compile(r"[^a-z0-9]+")


def tree_root(state_dir: str | Path) -> Path:
    """``<state>/kite`` — the tree's root on disk (the store's layout)."""
    return ks.default_root(state_dir)


def slugify(text: str, fallback: str = "khong-ten") -> str:
    """A file/folder slug: lower-case ASCII, words joined by ``-``."""
    import unicodedata

    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    slug = _SLUG_BAD.sub("-", folded.lower()).strip("-")
    return slug or fallback


def _engine(ctx: Any):
    """The web's SQLAlchemy engine: ``ctx.store.engine`` (real app) or ``ctx.engine`` (tests)."""
    engine = getattr(ctx, "engine", None)
    if engine is None:
        store = getattr(ctx, "store", None)
        engine = getattr(store, "engine", None) if store is not None else None
    if engine is None:
        raise RuntimeError("không có engine SQLite cho kho kiến thức "
                           "(ctx cần .store.engine hoặc .engine)")
    return engine


def _write_file_0600(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def _write_text_atomic(path: Path, text: str) -> None:
    """Write text atomically (``.tmp`` + ``os.replace``), mode 0600 — like knowledge.py."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    _write_file_0600(temp, text.encode("utf-8"))
    os.replace(temp, path)


def split_by_heading(markdown: str) -> list[dict]:
    """Split Markdown into sections: ``[{heading, level, text}]``.

    A section starts at an ATX heading (``#``–``######``); text before the first
    heading is the preamble section (``heading`` None, level 0). A section keeps
    its heading line as its first line, so a file written from it still reads
    as a document. Blank sections (heading with no body) are dropped, except a
    lone heading-only document, which keeps its one section.
    """
    sections: list[dict] = []
    current = {"heading": None, "level": 0, "lines": []}
    for line in (markdown or "").splitlines():
        match = _HEADING_RE.match(line)
        if match:
            if current["lines"] or current["heading"] is not None:
                sections.append(current)
            current = {"heading": match.group(2), "level": len(match.group(1)), "lines": [line]}
        else:
            current["lines"].append(line)
    if current["lines"] or current["heading"] is not None:
        sections.append(current)
    out = []
    for section in sections:
        text = "\n".join(section["lines"]).strip() + "\n"
        if text.strip():
            out.append({"heading": section["heading"], "level": section["level"], "text": text})
    return out or ([{"heading": None, "level": 0, "text": (markdown or "").strip() + "\n"}]
                   if (markdown or "").strip() else [])


def topic_of(markdown: str, filename: str) -> str:
    """The topic folder of an upload: its first H1, else the file name stem."""
    for section in split_by_heading(markdown):
        if section["level"] == 1 and section["heading"]:
            return slugify(section["heading"], fallback=slugify(Path(filename).stem))
    return slugify(Path(filename).stem)


def split_document_to_tree(state_dir: str | Path, markdown: str, filename: str) -> list[str]:
    """Split converted Markdown into many ``.md`` files under its topic folder.

    One file per heading section; the preamble (before the first heading) goes
    to ``mo-dau.md`` when there is one. File names come from the section heading
    (``-2``, ``-3`` ... when two sections share a heading). Files are written
    under ``Kiến thức/<topic>/``; the caller registers them in the store
    (``KnowledgeStore.sync_tree``), which chunks them. Returns the relative
    paths written, in document order.
    """
    topic = topic_of(markdown, filename)
    sections = split_by_heading(markdown)
    written: list[str] = []
    used: set[str] = set()
    for section in sections:
        base = slugify(section["heading"]) if section["heading"] else "mo-dau"
        name, suffix = base, 1
        while name in used:
            suffix += 1
            name = f"{base}-{suffix}"
        used.add(name)
        rel = f"{DIR_KNOWLEDGE}/{topic}/{name}.md"
        _write_text_atomic(tree_root(state_dir) / rel, section["text"])
        written.append(rel)
    return written


def _file_view(row: dict) -> dict:
    """The JSON shape of one indexed file (tree node + PUT response)."""
    return {"id": row["id"], "path": row["rel_path"], "rel_path": row["rel_path"],
            "tier": row["tier"], "repo": row["repo"], "topic": row["topic"],
            "approval_status": row["approval_status"], "embedding_status": row["embedding_status"],
            "chunk_count": row["chunk_count"], "updated_at": row["updated_at"]}


def _tree_node(name: str, rel: str | None, children: list | None = None,
               kind: str = "folder", **extra) -> dict:
    node: dict = {"name": name, "kind": kind, **extra}
    if rel is not None:
        node["path"] = rel
    if children is not None:
        node["children"] = children
    return node


def list_tree(state_dir: str | Path, store: ks.KnowledgeStore) -> dict:
    """The whole tree: root ``"kite"`` → two branches, each a folder of ``.md`` files.

    The store is synced with the disk first, so a file added or removed by hand
    shows up (or disappears) here. A branch with no files yet reports
    ``children: []`` and the ``note`` says there is no real data yet — nothing
    is invented to fill it.
    """
    root = tree_root(state_dir)
    store.sync_tree(root)
    files = store.list_files()
    branches = []
    for tier, dirname, label in ((ks.TIER_KNOWLEDGE, DIR_KNOWLEDGE, "Kiến thức theo chủ đề"),
                                 (ks.TIER_LESSON, DIR_LESSON, "Bài học theo repo")):
        groups: dict[str, list[dict]] = {}
        for row in files:
            if row["tier"] != tier:
                continue
            key = row["topic"] if tier == ks.TIER_KNOWLEDGE else row["repo"]
            groups.setdefault(key or "", []).append(row)
        children = [
            _tree_node(group, f"{dirname}/{group}",
                       [_tree_node(Path(row["rel_path"]).name, row["rel_path"], kind="file",
                                   **{k: _file_view(row)[k] for k in
                                      ("id", "approval_status", "embedding_status", "chunk_count")})
                        for row in sorted(rows, key=lambda r: Path(r["rel_path"]).name.lower())])
            for group, rows in sorted(groups.items())
        ]
        node = _tree_node(label, dirname, children)
        if not children:
            node["note"] = NO_DATA_NOTE
        branches.append(node)
    tree: dict = {"name": "kite", "kind": "root", "children": branches}
    if not files:
        tree["note"] = NO_DATA_NOTE
    return tree


def _chunk_view(store_row: dict, chunk: dict) -> dict:
    """One chunk with the file/repo/tier/approval metadata an embedder needs."""
    return {"file": store_row["rel_path"], "repo": store_row["repo"], "tier": store_row["tier"],
            "approval": store_row["approval_status"], "heading": chunk["heading"],
            "level": chunk["heading_level"], "text": chunk["text"],
            "chunk_index": chunk["idx"]}


def list_chunks(state_dir: str | Path, store: ks.KnowledgeStore,
                file: str | None = None) -> list[dict]:
    """Chunks of approved, still-valid files (pending content is never chunked).

    Chunk lấy trong một câu SQL cho hết các file (``list_chunks_for_files``):
    bản cũ gọi ``store.list_chunks`` riêng từng file nên một lần search trên
    N file chạy N+1 câu SQL. Thứ tự trả về không đổi: file theo rel_path,
    chunk theo idx trong file.
    """
    rows = store.list_files(embeddable_only=True)
    if file is not None:
        rows = [row for row in rows if row["rel_path"] == file]
    by_file = store.list_chunks_for_files([row["id"] for row in rows])
    entries: list[dict] = []
    for row in rows:
        entries.extend(_chunk_view(row, chunk) for chunk in by_file.get(row["id"], []))
    return entries


def _fold(text: str) -> str:
    """Gập dấu + chữ thường để tìm kiếm không dấu: 'mật khẩu' == 'mat khau'.

    NFKD chỉ tách dấu tổ hợp (ậ → a + ̣); chữ ``đ`` là một chữ cái riêng
    nên phải đổi tay sang ``d`` — nếu không ``doi`` không bao giờ khớp ``Đổi``.
    """
    import unicodedata

    decomposed = unicodedata.normalize("NFKD", text or "")
    folded = "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()
    return folded.replace("đ", "d")


def search_chunks(state_dir: str | Path, store: ks.KnowledgeStore,
                  query: str, limit: int = 10) -> list[dict]:
    """Keyword search over the chunk store (diacritic-insensitive, heading first).

    This is keyword search over the chunk store — NOT vector retrieval (there
    is no vector index in this repo; see the module docstring). A chunk matches
    when the query appears in its heading or its text; diacritics are folded,
    so ``mat khau`` finds ``mật khẩu`` (same rule as the page's tree search).
    """
    needle = _fold(query)
    if not needle:
        return []
    scored: list[tuple[int, dict]] = []
    for chunk in list_chunks(state_dir, store):
        heading = _fold(chunk.get("heading") or "")
        text = _fold(chunk.get("text") or "")
        if needle in heading:
            scored.append((0, chunk))
        elif needle in text:
            scored.append((1, chunk))
    scored.sort(key=lambda item: item[0])
    return [chunk for _, chunk in scored[:limit]]


def list_approved_lessons(state_dir: str | Path, store: ks.KnowledgeStore) -> list[dict]:
    """Approved lessons grouped by repo, from the store's tree files.

    Each repo is ``{"repo": <repo key>, "repo_key": <key>, "lessons": [<file
    text, oldest first>], "files": [<tree rel path>]}``. Repos with no approved
    lesson are left out; when there are none at all the list is empty.
    """
    root = tree_root(state_dir)
    repos: dict[str, dict] = {}
    for row in store.list_files(tier=ks.TIER_LESSON, approval=ks.APPROVAL_APPROVED):
        try:
            text = (root / row["rel_path"]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        group = repos.setdefault(row["repo"] or "", {"repo": row["repo"], "repo_key": row["repo"],
                                                     "lessons": [], "files": []})
        group["lessons"].append(text.strip())
        group["files"].append(row["rel_path"])
    return [repos[key] for key in sorted(repos)]


def approve_lesson(state_dir: str | Path, store: ks.KnowledgeStore, entry_id: str) -> dict:
    """Approve one pending lesson: into ``memory/*.md`` AND as a tree file, then chunk it.

    ``memory.approve_pending`` writes the effective lesson (with its approval
    date label); this function then writes the same lesson as one ``.md`` file
    under ``Bài học/<repo-key>/<entry_id>.md`` and registers + approves it in
    the store, so the approved lesson — and only an approved lesson — enters
    the chunk store. Raises ``ValueError`` when there is no such pending entry
    or the entry is not a lesson. The kind is checked BEFORE approving, so a
    non-lesson entry (e.g. a standing preference) is left untouched in the
    queue instead of being applied and then reported as a failure.
    """
    pending = memory.list_pending(state_dir)
    entry = next((e for e in pending if e.get("id") == entry_id), None)
    if entry is None:
        raise ValueError(f"không có mục chờ duyệt '{entry_id}'; "
                         f"xem danh sách bằng `kite memory list-pending`")
    if entry.get("kind") != "lesson":
        raise ValueError(f"mục chờ duyệt '{entry_id}' không phải bài học")
    report = memory.approve_pending(state_dir, entry_id)
    repo_key = memory.repo_key(report["repo"]) if report.get("repo") else "repo"
    text = report.get("text", "")
    rel = f"{DIR_LESSON}/{repo_key}/{entry_id}.md"
    _write_text_atomic(tree_root(state_dir) / rel,
                       f"# Bài học — {report.get('repo', repo_key)}\n\n{text}\n")
    saved = store.register_file(tree_root(state_dir), rel)
    approved = store.approve(saved["id"])
    return {**report, "file": rel, "memory_file": report.get("file"),
            "tree_file": _file_view(approved)}


def create_router(ctx: Any, auth: Callable[[Request], Any],
                  audit: Callable[..., None]) -> APIRouter:
    """Build the Knowledge-page router (mounted by the integration wave; see module docstring)."""
    engine = _engine(ctx)
    store = ks.KnowledgeStore(engine)
    store.migrate()
    router = APIRouter()

    @router.get("/api/knowledge-tree")
    async def get_tree(request: Request):
        auth(request)
        return await asyncio.to_thread(list_tree, ctx.state_dir, store)

    @router.get("/api/knowledge-tree/files/{rel:path}")
    async def read_file(rel: str, request: Request):
        auth(request)
        try:
            ks.validate_rel_path(rel)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        target = tree_root(ctx.state_dir) / rel
        try:
            text = await asyncio.to_thread(target.read_text, encoding="utf-8")
        except FileNotFoundError:
            raise HTTPException(404, "không có file này trong cây kiến thức")
        except OSError as exc:
            raise HTTPException(404, "không có file này trong cây kiến thức") from exc
        return PlainTextResponse(text)

    @router.put("/api/knowledge-tree/files/{rel:path}")
    async def save_file(rel: str, request: Request):
        session = auth(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(400, "body phải là JSON")
        if not isinstance(body, dict) or not isinstance(body.get("content"), str):
            raise HTTPException(400, "body phải là object JSON với trường content là chuỗi")
        try:
            saved = await asyncio.to_thread(store.update_file_text,
                                            tree_root(ctx.state_dir), rel, body["content"])
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except FileNotFoundError:
            raise HTTPException(404, "không có file này trong cây kiến thức; chỉ sửa file đã có")
        audit(session, "knowledge_tree_save", rel, True, {"chunks": saved["chunk_count"]})
        return {"ok": True, "path": rel, "file": _file_view(saved),
                "chunk_count": saved["chunk_count"]}

    @router.post("/api/knowledge-tree/upload", status_code=201)
    async def upload_files(request: Request, files: list[UploadFile] = File(...)):
        session = auth(request)
        if not files:
            raise HTTPException(400, "chưa chọn file nào")
        results: list[dict] = []
        for upload in files:
            filename = upload.filename or ""
            data = await upload.read(know.MAX_FILE_BYTES + 1)
            if len(data) > know.MAX_FILE_BYTES:
                results.append({"filename": filename, "ok": False,
                                "error": "file quá lớn; tối đa 20 MB"})
                continue
            try:
                meta = await asyncio.to_thread(
                    know.ingest_document, ctx.state_dir, filename, data, "global", None, [])
            except ValueError as exc:
                results.append({"filename": filename, "ok": False, "error": str(exc)})
                continue
            doc_id = meta["doc_id"]
            if meta["status"] == "converting":
                # A scan: MarkItDown found (near-)no text. Start the Docling job
                # the same way the existing upload endpoint does; the tree split
                # waits for the reconversion — nothing is split from near-empty text.
                try:
                    from . import docling_job

                    await asyncio.to_thread(docling_job.request_reconvert, ctx.state_dir,
                                            doc_id, reason="auto-scan")
                except Exception:
                    pass
                results.append({"filename": filename, "ok": True, "doc_id": doc_id,
                                "status": "converting", "files": [],
                                "note": "file quét (ít chữ): đang chuyển đổi lại bằng Docling; "
                                        "tách file chờ chuyển đổi xong"})
                continue
            markdown = await asyncio.to_thread(know.read_markdown, ctx.state_dir, doc_id)
            written = await asyncio.to_thread(split_document_to_tree, ctx.state_dir,
                                              markdown, filename)
            await asyncio.to_thread(store.sync_tree, tree_root(ctx.state_dir))
            total = 0
            for rel in written:
                row = await asyncio.to_thread(store.get_file, None, rel_path=rel)
                total += row["chunk_count"] if row else 0
            audit(session, "knowledge_tree_upload", doc_id, True,
                  {"filename": filename, "files": len(written)})
            results.append({"filename": filename, "ok": True, "doc_id": doc_id,
                            "status": "ready", "files": written,
                            "chunks": {"files": len(written), "chunks": total}})
        return {"results": results}

    @router.get("/api/knowledge-tree/lessons/pending")
    async def pending_lessons(request: Request):
        auth(request)
        pending = await asyncio.to_thread(memory.list_pending, ctx.state_dir)
        lessons = [entry for entry in pending if entry.get("kind") == "lesson"]
        return {"lessons": lessons,
                **({} if lessons else {"note": NO_DATA_NOTE})}

    @router.get("/api/knowledge-tree/lessons")
    async def approved_lessons(request: Request):
        auth(request)
        repos = await asyncio.to_thread(list_approved_lessons, ctx.state_dir, store)
        return {"repos": repos, **({} if repos else {"note": NO_DATA_NOTE})}

    @router.post("/api/knowledge-tree/lessons/{entry_id}/approve")
    async def approve_lesson_route(entry_id: str, request: Request):
        session = auth(request)
        try:
            report = await asyncio.to_thread(approve_lesson, ctx.state_dir, store, entry_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc))
        audit(session, "knowledge_lesson_approve", entry_id, True, {"file": report["file"]})
        return report

    @router.post("/api/knowledge-tree/lessons/{entry_id}/reject")
    async def reject_lesson_route(entry_id: str, request: Request):
        session = auth(request)
        try:
            report = await asyncio.to_thread(memory.reject_pending, ctx.state_dir, entry_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc))
        audit(session, "knowledge_lesson_reject", entry_id, True)
        return report

    @router.get("/api/knowledge-tree/search")
    async def search(request: Request, q: str = "", limit: int = 10):
        auth(request)
        if not q.strip():
            raise HTTPException(400, "thiếu từ khóa tìm kiếm (q)")
        results = await asyncio.to_thread(search_chunks, ctx.state_dir, store, q, limit)
        return {"query": q, "results": results,
                "retrieval": "keyword-over-chunks (chưa có vector DB; xem docstring của knowledge_api)",
                **({} if results else {"note": NO_DATA_NOTE})}

    @router.get("/api/knowledge-tree/chunks")
    async def list_chunks_route(request: Request, file: str | None = None):
        auth(request)
        chunks = await asyncio.to_thread(list_chunks, ctx.state_dir, store, file)
        return {"chunks": chunks, **({} if chunks else {"note": NO_DATA_NOTE})}

    return router
