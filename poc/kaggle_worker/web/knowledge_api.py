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

Endpoint inventory (all under ``/api/knowledge-tree``)
------------------------------------------------------
Two tabs of the page, backed here:

* Tab "Kiến thức" (approved tree): ``GET /`` (whole tree — ONLY approved,
  still-valid files; pending/rejected/expired files never appear, so counts
  derived from the tree count approved files only), ``GET/PUT
  /files/<rel>`` (read/edit one file, re-chunked at once), ``POST /upload``
  (split by heading into many files), ``GET /lessons`` (approved, still-valid
  lessons grouped by repo), ``GET /search`` and ``GET /chunks`` (RAG-facing
  reads — both list ONLY embeddable files, see below).
* Tab "Chờ duyệt" (pending queue): ``GET /lessons/pending`` returns the flat
  ``lessons`` list (queue order, the shape the page reads), ``groups`` — the
  same lessons grouped by exact repo string (``group_pending_by_repo``), so
  the tab can render one group per repo without regrouping client-side — AND
  ``files``: tree files whose approval is still ``pending`` (e.g. a lesson
  file placed on disk by hand) PLUS expired lessons awaiting re-approval
  (``expired: true``, effective ``approval_status: "expired"`` — both
  ``/expire``-marked files and approved files past TTL by ``approved_at``),
  each with its text; decide one with ``POST /files/<rel>/approve`` /
  ``.../reject`` below (re-approving an expired file stamps a new
  ``approved_at`` and returns it to the tree; editing it never revives it).
  Rejected files are in neither tab. ``PUT /lessons/<id>`` ``{"text"}`` saves an edited draft of
  a queued lesson (normalised like ``propose_lesson``: one line, 400 chars);
  ``POST /lessons/<id>/approve`` moves the entry out of the queue and into
  the tree (tab 1) — with an optional ``{"text"}`` body it approves the
  edited draft in the same call; ``POST /lessons/<id>/reject`` drops it
  without a file.

Embed gate + dedup + expiry (all store rules, exposed here so they are
operable — the store alone is not reachable from HTTP):

* ``GET /embeddable`` — files an embedder still has to (re-)embed: approved,
  still valid, ``not_embedded``/``stale``. Pending/rejected/expired files
  never appear here, in ``/search`` or in ``/chunks``.
* ``POST /files/<rel>/mark-embedded`` / ``.../mark-embedding-failed`` —
  the embedder reports back after writing (or failing to write) vectors.
* ``GET /lessons/duplicates`` — pairs of approved, still-valid lessons in
  one repo whose folded-word Jaccard similarity is >= 0.8
  (``DUPLICATE_SIMILARITY``, pinned — no threshold parameter, the gate is
  not negotiable per call). Only embeddable lessons are compared, so
  pending/rejected/expired content never surfaces as a pair.
* ``POST /lessons/merge`` ``{"source_id", "target_id"}`` — merge one lesson
  into another (source text appended under a "Gộp từ …" heading, target
  re-chunked, source file deleted, source row kept as a tombstone). BOTH
  ends must be embeddable (approved + still valid); otherwise 400 naming
  the blocked end and its state — unapproved content can never be merged
  into the tree/RAG, and an approved lesson can never be merged away into
  a pending file.
* ``POST /lessons/expire`` — mark approved lessons past the 180-day TTL
  (``LESSON_TTL_DAYS``, counted from ``approved_at`` — the approval time,
  not the last edit) as ``expired``. Expiry does NOT run on reads: a GET
  never mutates approval state. But even before ``/expire`` is called, an
  over-TTL lesson is already excluded from ``/search``, ``/chunks`` and
  ``/embeddable`` — ``is_embeddable`` checks wall-clock time on every read —
  and editing it does not revive it; only re-approval (a new
  ``approved_at``) does.
* ``POST /files/<rel>/approve`` / ``.../reject`` — file-level approval:
  re-approve an expired lesson (it lives again) or reject a tree file.
  Every mutating endpoint above is audited.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid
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
    # O_NOFOLLOW: a symlinked target is refused, never written through.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.fchmod(fd, 0o600)  # os.open's mode is ignored for a pre-existing file
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def _write_text_atomic(path: Path, text: str) -> None:
    """Write text atomically (unique temp + ``os.replace``), mode 0600 — like knowledge.py.

    The temp is unique per write (mkstemp: O_EXCL, 0600 from birth), so a
    planted ``<name>.tmp`` symlink is never written through."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(text.encode("utf-8"))
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def split_by_heading(markdown: str) -> list[dict]:
    """Split Markdown into sections: ``[{heading, level, text}]``.

    A section starts at an ATX heading (``#``–``######``); text before the first
    heading is the preamble section (``heading`` None, level 0). A section keeps
    its heading line as its first line, so a file written from it still reads
    as a document. Blank sections (heading with no body) are dropped, except a
    lone heading-only document, which keeps its one section. A ``#`` line
    inside a code fence (```/~~~) is code, not a heading — it never starts a
    section (the same rule ``knowledge_store.chunk_markdown`` applies).
    """
    sections: list[dict] = []
    current = {"heading": None, "level": 0, "lines": []}
    fence: str | None = None
    for line in (markdown or "").splitlines():
        was_fenced = fence is not None
        fence = ks.fence_after(line, fence)
        match = None if (was_fenced or fence is not None) else _HEADING_RE.match(line)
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
            "chunk_count": row["chunk_count"], "updated_at": row["updated_at"],
            "approved_at": row.get("approved_at")}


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
    is registered (or dropped) before the tree is built. The tree holds ONLY
    approved, still-valid files (``KnowledgeStore.is_embeddable`` — the same
    gate RAG reads use): a pending file (e.g. a lesson placed on disk by hand,
    registered ``pending`` by ``sync_tree``) is NOT in the tree — it is listed
    by ``GET /lessons/pending`` under ``files`` instead, where it can be
    approved/rejected through the file endpoints. A rejected file is in
    neither place; an expired file (including an approved lesson past its
    TTL, even before ``/expire`` runs) is listed by ``GET /lessons/pending``
    under ``files`` with ``expired: true`` so it can be re-approved from
    tab "Chờ duyệt". Tree counts the page derives from the nodes
    therefore count approved files only. A branch with no approved files yet
    reports ``children: []`` and the ``note`` says there is no real data yet —
    nothing is invented to fill it.
    """
    root = tree_root(state_dir)
    store.sync_tree(root)
    files = [row for row in store.list_files() if store.is_embeddable(row)]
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
    text, oldest first>], "files": [<tree rel path>]}``. Only approved,
    still-valid lessons count (the same ``is_embeddable`` gate as the tree —
    an over-TTL lesson is out even before ``/expire`` runs). Repos with no
    such lesson are left out; when there are none at all the list is empty.
    """
    root = tree_root(state_dir)
    repos: dict[str, dict] = {}
    rows = store.list_files(tier=ks.TIER_LESSON, approval=ks.APPROVAL_APPROVED)
    for row in (r for r in rows if store.is_embeddable(r)):
        try:
            text = (root / row["rel_path"]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        group = repos.setdefault(row["repo"] or "", {"repo": row["repo"], "repo_key": row["repo"],
                                                     "lessons": [], "files": []})
        group["lessons"].append(text.strip())
        group["files"].append(row["rel_path"])
    return [repos[key] for key in sorted(repos)]


def list_pending_files(state_dir: str | Path, store: ks.KnowledgeStore) -> list[dict]:
    """Files awaiting a decision, for tab "Chờ duyệt" (the ``files`` field).

    The disk is synced first, so a lesson file placed on disk by hand (which
    ``sync_tree`` registers as ``pending``) shows up here instead of silently
    vanishing when the approved-only tree filters it out. Each entry is the
    file view (``id``, ``rel_path``/``path``, ``tier``, ``repo``/``topic``,
    ``approval_status``, ``chunk_count``, ``updated_at``, ``approved_at``)
    plus ``name``, the file's ``text`` so the tab can render it without a
    second read, and ``expired`` (bool). Decide one with the existing file
    endpoints: ``POST /files/<rel>/approve`` (it joins the tree) or
    ``POST /files/<rel>/reject`` (it leaves both tabs).

    Expired lessons are listed here too — both files already marked
    ``expired`` by ``/expire`` and approved files past their TTL by
    ``approved_at`` (out of the tree already, before ``/expire`` runs) —
    with ``expired: true`` and effective ``approval_status: "expired"``, so
    the owner can re-approve them from the same tab (approval stamps a new
    ``approved_at`` and the file returns to the tree). Editing an expired
    file never revives it by itself. Rejected files are never listed.
    """
    root = tree_root(state_dir)
    store.sync_tree(root)
    now = store.clock()
    pending = []
    for row in store.list_files():
        expired = (row["approval_status"] == ks.APPROVAL_EXPIRED
                   or store.is_expired(row, now))
        if row["approval_status"] != ks.APPROVAL_PENDING and not expired:
            continue
        try:
            text = (root / row["rel_path"]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
        entry = {**_file_view(row), "name": Path(row["rel_path"]).name,
                 "text": text, "expired": expired}
        if expired:
            entry["approval_status"] = ks.APPROVAL_EXPIRED
        pending.append(entry)
    return pending


def group_pending_by_repo(pending: list[dict]) -> list[dict]:
    """Group pending lessons by their exact repo string (tab "Chờ duyệt").

    Each group is ``{"repo": <repo string as queued>, "repo_key": <slug-hash
    of the repo, "" for a global entry>, "lessons": [<pending entry>] }``.
    Lessons keep their queue order inside a group; groups are sorted by the
    repo string so the tab renders deterministically. A global entry
    (``repo == ""``) forms its own group — pending lessons in practice
    always carry a repo (``memory.propose_lesson`` resolves one), so the
    empty-repo group only appears for entries queued by hand.
    """
    groups: dict[str, list[dict]] = {}
    for entry in pending:
        groups.setdefault(entry.get("repo") or "", []).append(entry)
    return [{"repo": repo,
             "repo_key": memory.repo_key(repo) if repo else "",
             "lessons": entries}
            for repo, entries in sorted(groups.items())]


def update_pending_lesson_text(state_dir: str | Path, entry_id: str, text: str) -> dict:
    """Save an edited draft of one pending lesson; returns the updated entry.

    The queue stays ``memory.py``'s ``pending.json`` — this rewrites the one
    entry's ``text`` in place under the same lock ``memory`` itself uses, so a
    later approve (by any path) writes the edited text. The text is
    normalised exactly like ``memory.propose_lesson`` (whitespace folded to
    one line, capped at ``memory.LINE_CHARS``) because the effective store
    keeps one line per lesson. Raises ``LookupError`` when no pending entry
    has this id and ``ValueError`` when the entry is not a lesson or the text
    is empty; nothing is written in either case.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text phải là chuỗi không rỗng")
    normalized = " ".join(text.split())[:memory.LINE_CHARS]
    with memory.joblock.updating(memory.pending_path(state_dir)):
        entries = memory._load_pending(state_dir)
        for entry in entries:
            if entry.get("id") == entry_id:
                if entry.get("kind") != "lesson":
                    raise ValueError(f"mục chờ duyệt '{entry_id}' không phải bài học")
                entry["text"] = normalized
                memory._save_pending(state_dir, entries)
                return dict(entry)
    raise LookupError(f"không có mục chờ duyệt '{entry_id}'; "
                      f"xem danh sách bằng `kite memory list-pending`")


def approve_lesson(state_dir: str | Path, store: ks.KnowledgeStore, entry_id: str,
                   text: str | None = None) -> dict:
    """Approve one pending lesson: into ``memory/*.md`` AND as a tree file, then chunk it.

    ``memory.approve_pending`` writes the effective lesson (with its approval
    date label); this function then writes the same lesson as one ``.md`` file
    under ``Bài học/<repo-key>/<entry_id>.md`` and registers + approves it in
    the store, so the approved lesson — and only an approved lesson — enters
    the chunk store. With ``text`` given, the edited draft is saved first
    (``update_pending_lesson_text``) so the approval writes the edited text,
    not the queued original. Raises ``ValueError`` when there is no such
    pending entry or the entry is not a lesson. The kind is checked BEFORE
    approving, so a non-lesson entry (e.g. a standing preference) is left
    untouched in the queue instead of being applied and then reported as a
    failure.
    """
    if text is not None:
        update_pending_lesson_text(state_dir, entry_id, text)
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
        except UnicodeDecodeError:
            raise HTTPException(400, "file không phải văn bản UTF-8")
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
        if len(body["content"].encode("utf-8")) > know.MAX_FILE_BYTES:
            raise HTTPException(413, "nội dung quá lớn; tối đa 20 MB")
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
            doc_id = uuid.uuid4().hex
            try:
                # Same 120 s conversion budget as POST /api/knowledge: a
                # pathological file must not pin this request (or, via the
                # orphan drop, leave a half-saved document) forever.
                meta = await asyncio.wait_for(
                    asyncio.to_thread(
                        know.ingest_document, ctx.state_dir, filename, data,
                        "global", None, [], doc_id=doc_id),
                    timeout=120)
            except asyncio.TimeoutError:
                orphan = Path(ctx.state_dir) / "knowledge" / doc_id
                if orphan.is_dir() and not (orphan / "meta.json").is_file():
                    shutil.rmtree(orphan, ignore_errors=True)
                results.append({"filename": filename, "ok": False,
                                "error": "chuyển đổi quá lâu (quá 120 giây); thử lại sau"})
                continue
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
        files = await asyncio.to_thread(list_pending_files, ctx.state_dir, store)
        return {"lessons": lessons,
                "groups": group_pending_by_repo(lessons),
                "files": files,
                **({} if lessons or files else {"note": NO_DATA_NOTE})}

    @router.get("/api/knowledge-tree/lessons")
    async def approved_lessons(request: Request):
        auth(request)
        repos = await asyncio.to_thread(list_approved_lessons, ctx.state_dir, store)
        return {"repos": repos, **({} if repos else {"note": NO_DATA_NOTE})}

    @router.put("/api/knowledge-tree/lessons/{entry_id}")
    async def edit_pending_lesson_route(entry_id: str, request: Request):
        session = auth(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(400, "body phải là JSON")
        if (not isinstance(body, dict) or not isinstance(body.get("text"), str)
                or not body["text"].strip()):
            raise HTTPException(400, "body phải là object JSON với trường text là chuỗi không rỗng")
        try:
            updated = await asyncio.to_thread(update_pending_lesson_text,
                                              ctx.state_dir, entry_id, body["text"])
        except (LookupError, ValueError) as exc:
            raise HTTPException(404, str(exc))
        audit(session, "knowledge_lesson_edit", entry_id, True)
        return {"ok": True, "lesson": updated}

    @router.post("/api/knowledge-tree/lessons/{entry_id}/approve")
    async def approve_lesson_route(entry_id: str, request: Request):
        session = auth(request)
        # Optional {"text": ...}: approve the edited draft in one call. No body
        # at all approves the queued text as before, and so does a JSON object
        # without "text" (the page sends {} when there is no draft). A body
        # that is present but is not a JSON object is a 400 and approves
        # nothing — the same strictness as PUT /lessons/{id}, so a malformed
        # request can never silently approve the queued text.
        text = None
        if await request.body():
            try:
                body = await request.json()
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise HTTPException(400, "body phải là JSON")
            if not isinstance(body, dict):
                raise HTTPException(400, "body phải là object JSON")
            if "text" in body:
                if not isinstance(body["text"], str) or not body["text"].strip():
                    raise HTTPException(400, "trường text phải là chuỗi không rỗng")
                text = body["text"]
        # A repo_config proposal shares the pending queue (S7: the chat tool
        # proposes, the owner approves) but is not a lesson: approve it
        # through memory.approve_pending, which saves the config — no tree
        # file, no chunk. Lessons keep the approve_lesson path below.
        pending = await asyncio.to_thread(memory.list_pending, ctx.state_dir)
        entry = next((e for e in pending if e.get("id") == entry_id), None)
        if entry is not None and entry.get("kind") == "repo_config":
            if text is not None:
                raise HTTPException(400, "cấu hình repo không sửa text khi duyệt; "
                                         "từ chối rồi đề xuất lại")
            try:
                report = await asyncio.to_thread(memory.approve_pending, ctx.state_dir, entry_id)
            except ValueError as exc:
                raise HTTPException(404, str(exc))
            audit(session, "repo_config_approve", entry_id, True, {"file": report["file"]})
            return report
        try:
            report = await asyncio.to_thread(approve_lesson, ctx.state_dir, store,
                                             entry_id, text)
        except (LookupError, ValueError) as exc:
            raise HTTPException(404, str(exc))
        audit(session, "knowledge_lesson_approve", entry_id, True,
              {"file": report["file"], "edited": text is not None})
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

    @router.get("/api/knowledge-tree/lessons/duplicates")
    async def duplicate_lessons(request: Request, repo: str | None = None):
        # ``repo`` is the store repo key (the folder name under "Bài học",
        # the same value as the chunk/file "repo" field) — not an absolute path.
        auth(request)
        pairs = await asyncio.to_thread(store.find_duplicates, repo=repo)
        return {"duplicates": pairs, "threshold": ks.DUPLICATE_SIMILARITY,
                **({} if pairs else {"note": NO_DATA_NOTE})}

    @router.post("/api/knowledge-tree/lessons/merge")
    async def merge_lessons_route(request: Request):
        session = auth(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(400, "body phải là JSON")
        if not isinstance(body, dict):
            raise HTTPException(400, "body phải là object JSON với source_id và target_id")
        source_id, target_id = body.get("source_id"), body.get("target_id")
        if (not isinstance(source_id, int) or isinstance(source_id, bool)
                or not isinstance(target_id, int) or isinstance(target_id, bool)):
            raise HTTPException(400, "source_id và target_id phải là id số của file bài học")

        def _merge():
            source = store.get_file(source_id)
            target = store.get_file(target_id)
            if source is None or target is None:
                raise LookupError(f"không có bài học id={source_id if source is None else target_id}")
            return store.merge_lessons(tree_root(ctx.state_dir), source_id, target_id)

        try:
            merged = await asyncio.to_thread(_merge)
        except LookupError as exc:
            raise HTTPException(404, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        audit(session, "knowledge_lesson_merge", str(target_id), True,
              {"source_id": source_id, "target_id": target_id})
        return {"ok": True, "source_id": source_id, "target_id": target_id,
                "target": _file_view(merged)}

    @router.post("/api/knowledge-tree/lessons/expire")
    async def expire_lessons_route(request: Request):
        session = auth(request)
        expired = await asyncio.to_thread(store.expire_stale_lessons)
        audit(session, "knowledge_lesson_expire", "", True, {"expired": len(expired)})
        return {"expired": [_file_view(row) for row in expired], "count": len(expired),
                **({} if expired else {"note": NO_DATA_NOTE})}

    @router.get("/api/knowledge-tree/embeddable")
    async def embeddable_files(request: Request):
        auth(request)
        files = await asyncio.to_thread(store.embeddable_files)
        return {"files": [_file_view(row) for row in files],
                **({} if files else {"note": NO_DATA_NOTE})}

    def _mark_embedding(status_fn, action, name):
        async def _route(rel: str, request: Request):
            session = auth(request)
            try:
                ks.validate_rel_path(rel)
            except ValueError as exc:
                raise HTTPException(400, str(exc))

            def _mark():
                row = store.get_file(rel_path=rel)
                if row is None:
                    raise LookupError(f"không có file kiến thức '{rel}' trong cây")
                return status_fn(row["id"])

            try:
                marked = await asyncio.to_thread(_mark)
            except LookupError as exc:
                raise HTTPException(404, str(exc))
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            audit(session, action, rel, True)
            return {"ok": True, "file": _file_view(marked)}

        _route.__name__ = name
        return _route

    router.post("/api/knowledge-tree/files/{rel:path}/mark-embedded")(
        _mark_embedding(store.mark_embedded, "knowledge_mark_embedded",
                        "mark_embedded_route"))
    router.post("/api/knowledge-tree/files/{rel:path}/mark-embedding-failed")(
        _mark_embedding(store.mark_embedding_failed, "knowledge_mark_embedding_failed",
                        "mark_embedding_failed_route"))

    def _file_approval(approve_fn, action, name):
        async def _route(rel: str, request: Request):
            session = auth(request)
            try:
                ks.validate_rel_path(rel)
            except ValueError as exc:
                raise HTTPException(400, str(exc))

            def _apply():
                row = store.get_file(rel_path=rel)
                if row is None:
                    raise LookupError(f"không có file kiến thức '{rel}' trong cây")
                return approve_fn(row["id"])

            try:
                updated = await asyncio.to_thread(_apply)
            except LookupError as exc:
                raise HTTPException(404, str(exc))
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            audit(session, action, rel, True)
            return {"ok": True, "file": _file_view(updated)}

        _route.__name__ = name
        return _route

    router.post("/api/knowledge-tree/files/{rel:path}/approve")(
        _file_approval(store.approve, "knowledge_file_approve", "approve_file_route"))
    router.post("/api/knowledge-tree/files/{rel:path}/reject")(
        _file_approval(store.reject, "knowledge_file_reject", "reject_file_route"))

    @router.get("/api/knowledge-tree/search")
    async def search(request: Request, q: str = "", limit: int = 10):
        auth(request)
        if not q.strip():
            raise HTTPException(400, "thiếu từ khóa tìm kiếm (q)")
        # A negative limit would slice results from the end; clamp to the
        # same 1..100 window the page uses.
        limit = max(1, min(limit, 100))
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
